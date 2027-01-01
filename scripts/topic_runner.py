"""定时检索：按题目定期去抖音、小红书、B 站搜内容，整理正文、视频文字稿和图中文字

只用标准库，调用打包版 mediacrawler CLI；所有平台请求仍由 CLI 内的 pacing 节流
- 题目在 <根目录>/题目.json，自己编辑；物料按 题目/平台/作品 归档，每个题目有索引，根目录有汇总
- 每个平台各排各的时间，到点来一轮“刷手机”：可能先刷会儿首页推荐，搜一到几个词，
  每页只看卡片，按和题目的相关程度挑几条点开、看一会儿，偶尔翻一页评论，最后把相关的转文字、识别图中文字
- 一轮能用多少次访问动作（U，经节流放行的一次打开首页、搜索页、详情、评论页、推荐页各记 1）由“每轮预算”决定：
  连续两个正常活跃的日子都有收获、有一轮把预算用完还有词没搜完，就加 8；被要求验证就减半并停几个小时，
  恢复后还没干净跑过一轮、24 小时内又被要求就停一天；另有单轮和 24 小时的硬上限，不会无限放大
- 翻页位置只在同一轮里有效，下一轮从第一页重搜，按新增收益决定翻不翻下一页

用法：
  python scripts/topic_runner.py tick                 定时任务调用，哪个平台到点了就跑哪个
  python scripts/topic_runner.py now [--platform dy]  立刻跑一轮，不看时间，但仍遵守暂停、静默时段和上限
  python scripts/topic_runner.py report               只重写汇总
  python scripts/topic_runner.py install / uninstall  挂上或摘掉 launchd 定时任务（每 15 分钟检查一次）
"""
import argparse
import fcntl
import json
import math
import os
import plistlib
import random
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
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

# 策略版本：日志按它分开统计，旧策略的记录不和新的混在一起
POLICY = 2
NAMES = {'dy': '抖音', 'xhs': '小红书', 'bili': 'B 站'}
DAY = 86400
RISK = {'SEARCH_VERIFICATION_REQUIRED', 'VERIFICATION_REQUIRED'}  # 平台新要求验证，算一次出事
COOLDOWN = {'RATE_COOLDOWN'}  # 本机还在上次出事的冷却里，不算新出事
LOCAL_QUOTA = {'RATE_LIMITED', 'RATE_WAIT_EXCEEDED'}
AUTH = 'AUTH_REQUIRED'
LOCAL_START_DELAYS = (900, 1800, 3600)  # 本地启动失败，按检查周期退让，最多一小时
LOCAL_BUSY = {'WINDOW_IN_USE', 'PROFILE_BUSY', 'RESTING'}
ENDED = {'BUDGET_EXHAUSTED', 'DEADLINE_REACHED'}  # 预算或时间到了，正常收尾
# 逐条结果里这些只是这一条没成，不影响这一轮
SOFT = {'PARTIAL_RESULT', 'unavailable', 'no_speech', 'no_audio', 'audio_unavailable', 'unsupported', 'no_text', 'no_images', 'video'}

# 每轮预算（U）：起点、下限、单轮硬上限、每次加多少、24 小时硬上限
BUDGET_START = {'dy': 24, 'xhs': 24, 'bili': 64}
BUDGET_MIN, BUDGET_MAX, BUDGET_STEP, DAY_MAX = 8, 128, 8, 512
CEILING_DAYS = 7  # 出事后这么多天内，预算最多涨回出事时的下一档
SESSION_SECONDS = 20 * 60  # 刷首页和搜索最多 20 分钟，到点 CLI 也不再发起新访问
PROCESS_SECONDS = 10 * 60  # 整理另有 10 分钟，不然搜索把时间用光就永远轮不到整理
# 刷首页：开头刷的概率、中途再刷的概率、一轮最多占预算的比例和最多几页
FEED_FIRST, FEED_AGAIN, FEED_SHARE, FEED_PAGES = 0.5, 0.15, 0.25, [1, 1, 2]
# 每页点开几条（候选够的话）和权重；点开后看多久；三成概率再翻一页评论
OPEN_PER_PAGE = ([0, 1, 2, 3], [3, 4, 2, 1])
WATCH_MEDIAN, WATCH_MAX = 40, 300
READ_COMMENTS = 0.3
# 一个词一轮最多翻 3 页；新增相关的攒够 10 条，或连续两页新增相关不到两成，就不翻了
PAGES_PER_KEYWORD, ENOUGH_NEW, LOW_YIELD = 3, 10, 0.2
# 相关程度：先要命中核心词；达到 RELEVANT 才收进题目、算收益，达到 OPEN 才考虑点开
RELEVANT, OPEN = 4, 6
GENERIC = {'推荐', '攻略', '新手', '清单', '教程', '分享', '合集', '必看', '怎么', '什么', '一个', '最新', '大全'}
# CLI 的 --max-wait 最多 600 秒
WAIT_START, WAIT_MAX = 300, 600
EARLY_SESSIONS = 8
# 整理：每轮每类最多几条；给整理留的预算；失败后多久再试，一共试三次
PROCESS_PER_SESSION, PROCESS_RESERVE, REFRESH_PER_SESSION = 6, 4, 2
RETRY_DELAYS, MAX_TRIES = [1800, 7200], 3
# 词库：同一个词同一平台 30 天内基本不重搜；收获好的 7 天后三成概率回头再搜一次；搜过 3 次都没收获的淘汰
REPEAT_DAYS, REVISIT_DAYS, REVISIT_CHANCE, REVISIT_GAIN = 30, 7, 0.3, 5
KEYWORDS_PER_TOPIC, BANK_MAX, DEAD_AFTER = 4, 400, 3

DEFAULT_CONFIG = {
    'platforms': ['dy', 'xhs', 'bili'],
    # 这几个小时内不开新动作，像人一样休息；不想休息就改成 []
    'quiet_hours': [2, 7],
    # 每轮每个平台最多给几条没有平台字幕的视频做语音转写，转写吃 CPU
    'transcribe_without_subtitles': 2,
    # core_terms：必须命中其一才算相关（不写就取每个关键词的第一个词）；exclude_terms：命中就不要
    'topics': [
        # facets：和核心词组合成种子词的侧面（地点、季节、玩法……）；之后从相关作品的标题和话题标签里长新词
        {'name': '大理旅行', 'keywords': ['大理 12月 攻略', '大理 住宿 推荐', '洱海 骑行 路线'], 'platforms': ['dy', 'xhs', 'bili'],
         'exclude_terms': ['大理石'], 'facets': ['古城', '喜洲', '双廊', '苍山', '民宿', '美食', '冬天', '拍照', '自驾', '避坑']},
        {'name': '露营入门', 'keywords': ['露营 新手 装备清单', '冬季露营 保暖'], 'platforms': ['dy', 'xhs', 'bili']},
    ],
}


def now():
    return time.time()


def stamp(seconds=None):
    return datetime.fromtimestamp(seconds or now()).strftime('%m-%d %H:%M')


def broken(path, error):
    """状态或题目文件读不了、不合法：停下等人处理，不能悄悄重置掉暂停、预算和出事记录"""
    marker = RUN_DIR / f'{path.name}.broken'
    if not marker.exists():  # 每 15 分钟都会撞上，只提醒一次
        marker.write_text(str(error), encoding='utf-8')
        notify(f'{path.name} 读不了，定时检索已停下，修好或删掉这个文件后会自动恢复')
    log('file-error', file=path.name, error=str(error)[:200])
    raise SystemExit(f'{path} 读不了：{error}')


def load_strict(path, default):
    """文件不存在就用默认值；存在但读不了或坏了就停下"""
    if not path.exists():
        return default
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('顶层不是对象')
        return value
    except (OSError, ValueError) as error:
        broken(path, error)


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def log(event, **detail):
    """记一行日志；日志写不进去不影响暂停和记账（关键状态在 state.json 里）"""
    try:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        with LOG.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps({'time': datetime.now().isoformat(timespec='seconds'), 'event': event, 'policy': POLICY, **detail}, ensure_ascii=False) + '\n')
    except OSError:
        pass


def notify(message):
    """登录掉了、被要求验证这类要人处理的事，弹一条系统通知；通知失败只记一笔，不影响暂停和记账"""
    try:
        script = f'display notification {json.dumps(message, ensure_ascii=False)} with title "MediaCrawler 检索"'
        subprocess.run(['osascript', '-e', script], capture_output=True, timeout=30)
    except Exception as error:
        try:
            log('notify-error', error=f'{type(error).__name__}: {error}'[:200])
        except OSError:
            pass


def cli_command():
    override = os.environ.get('MEDIACRAWLER_CLI')
    if override:
        return [override]
    if APP_CLI.exists():
        return [str(APP_CLI)]
    return [str(REPO / '.venv' / 'bin' / 'mediacrawler')]


# 最近一次 CLI 调用的 run-summary（run_id、实际放行的访问动作数）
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


def error_location(error):
    """只接收 worker 生成的异常类型和项目内行号，不记录原始报错或平台链接。"""
    if error.get('code') != 'PLATFORM_ERROR':
        return None
    match = re.fullmatch(r'程序没料到的错误：([A-Za-z_]\w*)，在 ((?:desktop|mediacrawler_cli|media_platform)/[\w/]+\.py:\d+)',
                         str(error.get('message') or ''))
    return ' '.join(match.groups()) if match else None


def reported_usage():
    """run-summary 里的实际用量；没报、报得不完整或不是非负整数就返回 None，按用量未知处理"""
    total = (LAST_SUMMARY.get('usage') or {}).get('total')
    if LAST_SUMMARY.get('usage_complete') is not True or isinstance(total, bool) or not isinstance(total, int) or total < 0:
        return None
    return total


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


def parse_page(text):
    """search/feed/comments --format json 的输出：(条目, 下一页游标, 还有没有)"""
    try:
        payload = json.loads(text) if text.strip() else {}
    except ValueError:
        payload = {}
    if isinstance(payload, list):
        return [row for row in payload if isinstance(row, dict)], None, False
    if not isinstance(payload, dict):
        return [], None, False
    page = payload.get('page') or {}
    rows = [row for row in payload.get('items') or [] if isinstance(row, dict) and row.get('id')]
    return rows, page.get('next_cursor'), page.get('has_more') is True


def pause(short=False):
    """动作之间像人一样停一下：多数几十秒，偶尔停好几分钟"""
    if os.environ.get('TOPIC_FAST'):
        return
    seconds = random.lognormvariate(math.log(25 if short else 45), 0.6)
    if not short and random.random() < 0.12:
        seconds += random.uniform(150, 360)
    time.sleep(min(seconds, 600))


def watch():
    """点开后停一会儿再做下一件事：多数几十秒，偶尔好几分钟；只是间隔，平台那边看不到“播放”"""
    if os.environ.get('TOPIC_FAST'):
        return
    time.sleep(min(random.lognormvariate(math.log(WATCH_MEDIAN), 0.8), WATCH_MAX))


def safe_name(text, limit=28):
    text = re.sub(r'[\\/:*?"<>|\n\r\t#]+', ' ', text or '').strip()
    return (text[:limit].strip() or '无标题')


def clock(seconds):
    seconds = int(seconds or 0)
    return f'{seconds // 60:02d}:{seconds % 60:02d}'


def in_quiet(config, moment):
    quiet = config.get('quiet_hours') or []
    if len(quiet) != 2:
        return False
    start, end = quiet
    hour = moment.hour
    return start <= hour < end if start < end else hour >= start or hour < end


def quiet_starts(config, moment):
    """下一次进入静默时段的时刻（Unix 秒）；没有静默时段返回 None"""
    quiet = config.get('quiet_hours') or []
    if len(quiet) != 2:
        return None
    start = moment.replace(hour=quiet[0], minute=0, second=0, microsecond=0)
    if start <= moment:
        start += timedelta(days=1)
    return start.timestamp()


# ---------- 状态 ----------

def finite(value, name, low=None):
    """状态里的数字：布尔、非有限数、负数（有下限时）都不认，宁可停下也不能绕过暂停或上限"""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or (low is not None and value < low):
        raise ValueError(f'{name} 不是合法数字：{value!r}')
    return value


def validate_config(config):
    quiet = config.get('quiet_hours', [])
    if quiet != [] and not (isinstance(quiet, list) and len(quiet) == 2 and all(isinstance(h, int) and not isinstance(h, bool) and 0 <= h <= 23 for h in quiet)):
        raise ValueError(f'quiet_hours 要么是 []，要么是两个 0 到 23 的整数：{quiet!r}')
    if not isinstance(config.get('topics', []), list) or not isinstance(config.get('platforms', []), list):
        raise ValueError('topics 和 platforms 要是列表')
    for topic in config.get('topics', []):
        if not isinstance(topic, dict) or not isinstance(topic.get('name'), str) or not topic['name'].strip():
            raise ValueError(f'题目缺名字：{topic!r}')
    return config


def validate_state(state):
    """旧版本、当前版本都认；比当前新的版本、空对象、关键字段不合法都停下"""
    version = state.get('version', 1)
    if not isinstance(version, int) or isinstance(version, bool) or version > POLICY:
        raise ValueError(f'状态版本 {version!r} 比脚本新，请更新脚本')
    for key, kind in (('platforms', dict), ('items', dict), ('incidents', list)):
        if not isinstance(state.get(key), kind):
            raise ValueError(f'{key} 缺失或类型不对')
    for platform, info in state['platforms'].items():
        if not isinstance(info, dict):
            raise ValueError(f'{platform} 的状态不是对象')
        for key in ('paused_until', 'next_run_at', 'budget', 'last_incident_at', 'calibration_until', 'calibration_left',
                    'ceiling', 'ceiling_until'):
            if info.get(key) is not None:
                finite(info[key], f'{platform}.{key}', 0)
        for entry in info.get('usage', []):
            if not isinstance(entry, list) or len(entry) != 2:
                raise ValueError(f'{platform}.usage 记录不对：{entry!r}')
            finite(entry[0], f'{platform}.usage 时间', 0)
            finite(entry[1], f'{platform}.usage 用量', 0)
    for record_id, meta in state['items'].items():
        if not isinstance(meta, dict) or not isinstance(meta.get('folder'), str):
            raise ValueError(f'作品 {record_id} 的状态不对')
    if not isinstance(state.get('keywords', {}), dict):
        raise ValueError('keywords 类型不对')
    return state


def fresh_state():
    return {'version': POLICY, 'batches': 0, 'next_run_at': 0, 'platforms': {}, 'items': {}, 'incidents': []}


def platform_state(state, platform):
    """取一个平台的状态，缺的字段补默认值"""
    info = state['platforms'].setdefault(platform, {})
    if 'budget' not in info:
        info.update(budget=BUDGET_START.get(platform, 24), last_incident_at=None, last_adjustment_at=None,
                    calibration_until=0, calibration_left=None)
    for key, value in {'paused_until': 0, 'pause_reason': '', 'collected': 0, 'last_run': None, 'auth_lost': False,
                       'failures': 0, 'usage': [], 'sessions': [], 'sessions_run': 0, 'max_wait': WAIT_START,
                       'next_run_at': 0, 'calibration_left': None, 'calibration_until': 0,
                       'ceiling': None, 'ceiling_until': 0}.items():
        info.setdefault(key, value)
    info['budget'] = min(max(int(info['budget']), BUDGET_MIN), BUDGET_MAX)
    info['max_wait'] = min(max(int(info['max_wait'] or WAIT_START), WAIT_START), WAIT_MAX)
    return info


def migrate(state, platforms):
    """旧策略的状态整体迁一次：去掉速度档、天花板、条数上限和跨轮游标，保留暂停、登录和出事记录；
    已经跑了一阵的平台不重走头几轮的密集节奏，迁移后 24 小时是校准期，最多用两份起始预算"""
    if state.get('version') == POLICY and all('calibration_left' in info for info in state['platforms'].values()):
        return state
    old = state.get('version', 1) < POLICY
    for key in ('cursors', 'cursor_at', 'experiments', 'rotation'):
        state.pop(key, None)
    for platform in sorted(set(platforms) | set(state['platforms'])):
        if platform not in NAMES:
            continue
        info = state['platforms'].setdefault(platform, {})
        if 'budget' not in info:
            risky = [i['time'] for i in state['incidents'] if i.get('platform') == platform and i.get('code') in RISK]
            for key in ('level', 'ceiling', 'ceiling_at', 'daily_cap', 'local_top', 'streak', 'empty', 'cap_raised_at', 'history'):
                info.pop(key, None)
            info.update(budget=BUDGET_START[platform], last_incident_at=max(risky) if risky else None, last_adjustment_at=None,
                        next_run_at=info.get('next_run_at') or state.get('next_run_at', 0))
        if 'calibration_left' not in info:
            seasoned = old or state.get('batches', 0) > EARLY_SESSIONS
            spent = sum(units for t, units in info.get('usage', []) if now() - t < DAY)
            info['calibration_until'] = now() + DAY if seasoned else 0
            info['calibration_left'] = max(0, 2 * BUDGET_START[platform] - spent) if seasoned else None
            if seasoned:
                info['sessions_run'] = max(info.get('sessions_run', 0), EARLY_SESSIONS)
        platform_state(state, platform)
    for meta in state['items'].values():
        if 'topics' not in meta:
            meta['topics'] = [meta.pop('topic')] if meta.get('topic') else []
        if 'detail' not in meta or (meta.get('keyword') == '' and not meta.get('transcript')):
            # 旧策略每条都取过详情；没拿到可用字幕的不算完整，再在搜索里遇到时可以重新点开
            # （keyword 为空的是上一版迁移过来的，当时一律标成了完整，这里重新判断）
            record = load_record(meta) or {}
            has_input = (record.get('subtitles') or {}).get('status') == 'available' or record.get('contentType') != 'video' or meta.get('transcript')
            meta.update(detail=bool(has_input), score=meta.get('score') or RELEVANT, source='search', tries=0, next_try=0)
            meta.setdefault('keyword', '')
    state['version'] = POLICY
    return state


def used_today(info):
    """近 24 小时这个平台用掉（含正在预留）的访问动作（U）；顺手丢掉更早的记录"""
    info['usage'] = [entry for entry in info['usage'] if now() - entry[0] < DAY]
    return sum(units for _, units in info['usage'])


# ---------- 相关程度 ----------

def normalize(text):
    return unicodedata.normalize('NFKC', text or '').lower()


def usable(word):
    return len(word) >= 2 and word not in GENERIC and not word.isdigit() and not re.fullmatch(r'\d+月', word)


def topic_terms(topic):
    """(核心词, 辅助词)：核心词默认取每个关键词的第一个词，辅助词是关键词里其余的词和 match_terms"""
    keywords = [normalize(k).split() for k in topic.get('keywords') or [topic.get('name', '')]]
    core = {normalize(word) for word in topic.get('core_terms') or []} or {words[0] for words in keywords if words and usable(words[0])}
    extra = {word for words in keywords for word in words[1:]} | {normalize(word) for word in topic.get('match_terms') or []}
    return core, {word for word in extra if usable(word)} - core


def score(record, topic):
    """和题目的相关程度：没命中核心词就是 0；核心词在标题里最重，辅助词只加分，多词关键词整句出现再加，
    标题里有核心词但还没正文的加一点（点开有用）"""
    title, body = normalize(record.get('title')), normalize(record.get('text'))
    if any(normalize(word) in title + body for word in topic.get('exclude_terms') or []):
        return 0
    core, extra = topic_terms(topic)
    core_title = {word for word in core if word in title}
    core_body = {word for word in core if word in body} - core_title
    if not core_title and not core_body:
        return 0
    extra_title = {word for word in extra if word in title}
    extra_body = {word for word in extra if word in body} - extra_title
    value = min(4 * len(core_title), 8) + min(2 * len(extra_title), 6) + min(2 * len(core_body) + len(extra_body), 3)
    joined = (title + body).replace(' ', '')
    phrases = [normalize(phrase) for phrase in topic.get('keywords') or [] if len(normalize(phrase).split()) >= 2]
    if any(phrase.replace(' ', '') in joined for phrase in phrases):
        value += 3
    if core_title and len((record.get('text') or '').strip()) < 50:
        value += 2
    if topic.get('prefer') and record.get('contentType') == topic['prefer']:
        value += 1
    return value


def pick_weighted(candidates, count):
    """按 (分数-5)² 加权、不放回地挑几条"""
    pool, chosen = list(candidates), []
    while pool and len(chosen) < count:
        weights = [max(value - 5, 1) ** 2 for value, _ in pool]
        index = random.choices(range(len(pool)), weights)[0]
        chosen.append(pool.pop(index))
    return chosen


# ---------- 词库 ----------

SPLIT = re.compile(r'[\s，,。.!！?？|｜【】\[\]()（）<>《》~～、:：;；·…"“”\'#@/\\+＋\-—_=]+')


def compact(word):
    return normalize(word).replace(' ', '')


def bank(state, topic):
    """这个题目的词库；配置里的关键词和“核心词 + 侧面”是种子，缺了就补上"""
    words = state.setdefault('keywords', {}).setdefault(topic['name'], {})
    core, _ = topic_terms(topic)
    seeds = list(topic.get('keywords') or [topic['name']])
    for facet in topic.get('facets') or []:
        seeds += [f'{term} {facet}' for term in sorted(core) if compact(facet) not in compact(term)]
    for seed in seeds:
        words.setdefault(seed, {'source': 'seed', 'added': now(), 'last': {}, 'stats': {}})
    return words


def grow(state, topic, record):
    """从相关作品的话题标签和标题里长新词：必须含核心词、不含排除词，不和已有的词重复"""
    core, _ = topic_terms(topic)
    words = bank(state, topic)
    known = {compact(word) for word in words}
    text = f'{record.get("title") or ""} {record.get("text") or ""}'
    tags = [tag.replace('[话题]', '') for tag in re.findall(r'#([^#\s\[\]【】]{2,15})', text)]
    pieces = SPLIT.split(normalize(record.get('title') or ''))
    added = []
    for word, source in [(tag, 'tag') for tag in tags] + [(piece, 'title') for piece in pieces]:
        word = searchable(word)
        key = compact(word)
        limit = 12 if source == 'tag' else 10
        if not word or not 3 <= len(key) <= limit or key in known or not any(term in key and len(key) > len(term) + 1 for term in core):
            continue
        if any(compact(term) in key for term in topic.get('exclude_terms') or []):
            continue
        words[word] = {'source': source, 'added': now(), 'last': {}, 'stats': {}}
        known.add(key)
        added.append(word)
    if len(words) > BANK_MAX:
        # 先丢淘汰的，再丢最早长出来、一次没搜过的
        for word in sorted(words, key=lambda w: (not dead(words[w]), words[w]['source'] == 'seed', bool(words[w]['last']), words[w]['added'])):
            if len(words) <= BANK_MAX:
                break
            if words[word]['source'] != 'seed':
                del words[word]
    return added


CHATTY = re.compile(r'[我你他她咱吗吧呢啊呀哦哈嘛啦了]|真的|竟然|居然|千万|一定要|不要|别再|谁说|原来')


def searchable(word):
    """标题片段变成像人会搜的词：去掉表情和符号、开头的“5天4晚”“2h”这类，口语句子不要"""
    word = ''.join(ch for ch in normalize(word) if ch.isalnum() or ch == ' ').strip()
    word = re.sub(r'^(?:[0-9一二三四五六七八九十两百千]+[天晚日夜h小时分钟个次条月号件款种家元块岁人周年期w]?)+', '', word).strip()
    word = re.sub(r'^[的之在去和跟]+', '', word).strip()
    if not word or CHATTY.search(word):
        return ''
    return word


def dead(entry):
    searches = sum(stat[0] for stat in entry['stats'].values())
    return searches >= DEAD_AFTER and not sum(stat[1] for stat in entry['stats'].values())


def pick_keywords(state, topic, platform, count=KEYWORDS_PER_TOPIC):
    """挑这一轮要搜的词：这个平台 30 天内没搜过的优先，刚长出来、哪儿都没搜过的更优先；收获好的 7 天后偶尔回头"""
    words = bank(state, topic)
    candidates = []
    for word, entry in words.items():
        if dead(entry):
            continue
        last = entry['last'].get(platform)
        searches, gain = entry['stats'].get(platform, [0, 0])
        if last is None or now() - last >= REPEAT_DAYS * DAY:
            weight = 1 if entry['source'] == 'seed' else 2
            candidates.append((word, weight * (1.5 if not entry['last'] else 1)))
        elif now() - last >= REVISIT_DAYS * DAY and searches and gain / searches >= REVISIT_GAIN and random.random() < REVISIT_CHANCE:
            candidates.append((word, 1))
    if not candidates:
        # 都搜过了：挑最久没在这个平台搜的，宁可重复也不空转
        alive = [w for w, e in words.items() if not dead(e)] or list(words)
        return sorted(alive, key=lambda w: words[w]['last'].get(platform, 0))[:count]
    chosen = []
    while candidates and len(chosen) < count:
        index = random.choices(range(len(candidates)), [w for _, w in candidates])[0]
        chosen.append(candidates.pop(index)[0])
    return chosen


def searched(state, topic, platform, word, gained):
    entry = bank(state, topic).get(word)
    if entry is None:
        return
    entry['last'][platform] = now()
    searches, gain = entry['stats'].get(platform, [0, 0])
    entry['stats'][platform] = [searches + 1, gain + gained]


# ---------- 归档 ----------

def item_folder(topic, record):
    published = (record.get('publishedAt') or '')[:10] or datetime.now().strftime('%Y-%m-%d')
    short = record['id'].split(':')[-1][-8:]
    return ROOT / safe_name(topic['name'], 40) / NAMES[record['platform']] / f'{published} {safe_name(record.get("title"))} {short}'


def write_body(folder, record, meta):
    stats = record.get('statistics') or {}
    lines = [f'# {record.get("title") or "无标题"}', '',
             f'- 平台：{NAMES.get(record["platform"], record["platform"])} · {record.get("contentType") or ""}',
             f'- 作者：{record.get("author") or "未知"}',
             f'- 发布：{(record.get("publishedAt") or "未知")[:16].replace("T", " ")}',
             f'- 点赞：{stats.get("likes", record.get("likes", "未知"))}',
             f'- 链接：{record.get("url") or ""}',
             f'- 来自：{"、".join(meta["topics"])} / {meta["keyword"]}（{"推荐" if meta.get("source") == "feed" else "搜索"}）', '',
             '## 正文', '', (record.get('text') or '（没有正文）').strip(), '']
    (folder / '正文.md').write_text('\n'.join(lines), encoding='utf-8')


def merge(saved, record):
    """详情并进已有材料：空值不覆盖；已经拿到的字幕不被“没拿到”覆盖"""
    for key, value in record.items():
        if value in (None, '', [], {}):
            continue
        if key == 'subtitles' and (saved.get('subtitles') or {}).get('status') == 'available' and (value or {}).get('status') != 'available':
            continue
        saved[key] = value
    return saved


def archive(state, topic, keyword, record, relevance, source='search', full=False):
    """存一条作品；已存过的只补题目关联，拿到详情时合并字段并刷新标题作者，返回 (meta, 是不是新的)"""
    meta = state['items'].get(record['id'])
    fresh = meta is None
    if fresh:
        folder = item_folder(topic, record)
        meta = state['items'][record['id']] = {
            'topics': [topic['name']], 'platform': record['platform'], 'title': record.get('title') or '',
            'author': record.get('author') or '', 'url': record.get('url') or '', 'folder': str(folder),
            'collected_at': now(), 'type': record.get('contentType') or '', 'score': relevance, 'source': source,
            'keyword': keyword, 'detail': False, 'tries': 0, 'next_try': 0,
        }
        saved = dict(record)
    else:
        folder = Path(meta['folder'])
        if topic['name'] not in meta.setdefault('topics', []):
            meta['topics'].append(topic['name'])
        meta['score'] = max(meta.get('score') or 0, relevance)
        meta.setdefault('keyword', keyword)
        if not full:
            if not meta.get('detail') and record.get('url'):
                meta.update(url=record['url'], last_seen=now())
            return meta, False
        saved = merge(load_record(meta) or {}, record)
    if full:
        # 拿到完整详情：之前因为缺字幕、缺媒体失败的整理重新排队
        meta.update(detail=True, tries=0, next_try=0, title=saved.get('title') or meta['title'], author=saved.get('author') or meta['author'],
                    type=saved.get('contentType') or meta['type'], url=saved.get('url') or meta['url'])
        meta.pop('detail_failures', None)
        meta.pop('detail_retry_at', None)
    folder.mkdir(parents=True, exist_ok=True)
    save_json(folder / 'item.json', saved)
    write_body(folder, saved, meta)
    if relevance >= OPEN:
        added = grow(state, topic, saved)
        if added:
            log('grow', topic=topic['name'], words=added)
    return meta, fresh


def load_record(meta):
    try:
        return json.loads((Path(meta['folder']) / 'item.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


# ---------- 一轮 ----------

class Stop(Exception):
    """这一轮到此为止：出事、冷却、掉登录、本机额度、预算或时间用完"""


class BranchDone(Stop):
    """只是这个分支（刷首页）分到的预算用完，这一轮接着做别的"""


class Session:
    """一个平台的一轮：共享一份访问动作预算，统一记账和处理错误"""

    def __init__(self, state, config, platform, budget, calibrating=False):
        self.state, self.config, self.platform = state, config, platform
        self.calibrating, self.failed = calibrating, ''
        self.info = platform_state(state, platform)
        self.id = uuid.uuid4().hex[:8]
        self.budget, self.used, self.unknown = budget, 0, False
        # 截止：20 分钟或进入静默时段，取早的；交给 CLI，它在每次放行前也看
        quiet = quiet_starts(config, datetime.now())
        self.stop_at = min(now() + SESSION_SECONDS, quiet or math.inf)
        self.reason, self.exhausted, self.pending = '', False, False
        self.retry_at = None
        self.new_relevant, self.processed = 0, 0
        self.processing = False
        self.feed_left = max(2, int(budget * FEED_SHARE))
        self.feed_pages = random.choice(FEED_PAGES)
        self.transcribe_left = int(config.get('transcribe_without_subtitles', 2))

    def begin_processing(self):
        """进入整理：放开留给整理的预算，另给一段时间；静默时段照样停"""
        self.processing = True
        self.stop_at = min(now() + PROCESS_SECONDS, quiet_starts(self.config, datetime.now()) or math.inf)

    def left(self):
        """还能用多少；搜索和点开阶段给整理留一点"""
        reserve = 0 if self.processing else min(PROCESS_RESERVE, self.budget // 4)
        return self.budget - self.used - reserve

    def call(self, args, timeout, cap=None, rows_from=None):
        """跑一条 CLI 命令，返回 (stdout, 要不要停)：先在状态里预留额度再跑，按 run-summary 结算；
        要停时先把暂停、出事写进状态再记日志，调用方先存好已拿到的结果再抛出"""
        left = self.left()
        allowance = left if cap is None else min(cap, left)
        branch = cap is not None and cap < left
        if allowance < 1:
            if branch:
                return '', BranchDone('这个分支的预算用完')
            self.exhausted = True
            return '', Stop('预算用完')
        if now() >= self.stop_at:
            return '', Stop('这一轮时间到了')
        if in_quiet(self.config, datetime.now()):
            return '', Stop('进入静默时段')
        wait = self.info['max_wait']
        timeout = max(timeout, wait + 300)
        full = args + ['--non-interactive', '--action-budget', str(allowance), '--stop-at', str(int(self.stop_at)),
                       '--max-wait', str(wait), '--timeout', str(timeout)]
        # 先预留：脚本中途被杀也照全额算进 24 小时用量，下一轮不会多出额度
        entry = [now(), allowance]
        self.info['usage'].append(entry)
        if self.calibrating:
            self.info['calibration_left'] -= allowance
        save_json(STATE, self.state)
        started = now()
        _, stdout, error = run_cli(full, timeout)
        usage = reported_usage()
        if not LAST_SUMMARY and error.get('code') == 'PROFILE_BUSY':
            # 未取得资料锁时 CLI 在启动 worker 前就退出，没有 run-summary。
            usage = 0
        unknown = usage is None
        if unknown:
            usage, self.unknown = allowance, True
        entry[1] = usage  # 实际用量照实记，超出给的额度也不裁
        if self.calibrating:
            self.info['calibration_left'] = max(0, self.info['calibration_left'] + allowance - usage)
        self.used += usage
        rows = rows_from(stdout) if rows_from else []
        top = worst([error] + [{'code': row['code']} for row in rows if isinstance(row, dict) and row.get('code')])
        stop, message = self.handle(top, branch)
        # 顺序：改状态 → 存盘 → 日志 → 通知，后两步出问题也丢不了暂停和记账
        save_json(STATE, self.state)
        log('action', platform=self.platform, session=self.id, action=args[0], allowance=allowance, used=usage, unknown=unknown,
            groups=(LAST_SUMMARY.get('usage') or {}).get('groups'), run_id=LAST_SUMMARY.get('run_id'),
            browse=LAST_SUMMARY.get('browse'), location=error_location(top),
            started=datetime.fromtimestamp(started).isoformat(timespec='seconds'), seconds=round(now() - started), code=top.get('code'))
        if message:
            notify(message)
        return stdout, stop

    def handle(self, error, branch=False):
        """按最要紧的错误改状态，返回 (Stop 或 None, 要弹的通知)；只改内存，存盘和通知由调用方做"""
        code = error.get('code') or ''
        info = self.info
        if not code or code in SOFT:
            info.pop('start_failures', None)
            return None, None
        if code not in ENDED:
            self.failed = code  # 这一轮不算干净，后面再正常收尾也盖不掉
        if code in RISK:
            return Stop('平台要求验证'), incident(self.state, self.platform, error)
        if code in COOLDOWN:
            hold(info, max(int(error.get('retry_after') or 0), 600), '上次出事的冷却还没过')
            return Stop(info['pause_reason']), None
        if code == AUTH:
            return Stop('登录失效'), lose_auth(self.state, self.platform)
        if code in LOCAL_QUOTA:
            # 本机 10 分钟额度不够：不是平台的问题，不动预算，排队时长加一点，过会儿再来
            info['max_wait'] = min(info['max_wait'] * 2, WAIT_MAX)
            hold(info, max(int(error.get('retry_after') or 0), 600), '本机额度用满，稍后再来')
            return Stop(info['pause_reason']), None
        if code == 'BUDGET_EXHAUSTED':
            if branch:
                return BranchDone('这个分支的预算用完'), None
            self.exhausted = True
            return Stop('预算用完'), None
        if code == 'DEADLINE_REACHED':
            return Stop('这一轮时间到了'), None
        location = error_location(error)
        retry_after = int(error.get('retry_after') or 0)
        if code in LOCAL_BUSY:
            reason = '浏览器休息中' if code == 'RESTING' else '采集窗口正在使用'
            hold(info, max(900, retry_after), reason)
            self.retry_at = info['paused_until']
            return Stop(reason), None
        # 仅当整轮确定没有发生访问，且错误能定位到本地启动时，才缩短等待。
        startup = code == 'BROWSER_START_FAILED' or (location and location.startswith(('ImportError ', 'ModuleNotFoundError ')))
        if startup and not self.used and not self.unknown:
            count = info['start_failures'] = info.get('start_failures', 0) + 1
            delay = LOCAL_START_DELAYS[min(count, len(LOCAL_START_DELAYS)) - 1]
            reason = f'本机启动失败 {count} 次（{location or code}）'
            hold(info, max(delay, retry_after), reason)
            self.retry_at = info['paused_until']
            return Stop(reason), f'{NAMES[self.platform]}{reason}' if count == 1 else None
        info['failures'] += 1
        minutes = min(30 * 2 ** min(info['failures'] - 1, 4), 8 * 60)
        detail = f'{code} · {location}' if location else code
        hold(info, minutes * 60, f'失败 {info["failures"]} 次（{detail}），暂停 {minutes} 分钟')
        return Stop(info['pause_reason']), None


def hold(info, seconds, reason):
    """暂停一个平台；已经有更晚的暂停（比如被要求验证）就不缩短、不改原因"""
    until = now() + seconds
    if until > info['paused_until']:
        info['paused_until'], info['pause_reason'] = until, reason


def worst(errors):
    """几个阶段的错误里挑最要紧的：平台验证 > 冷却 > 掉登录 > 本机额度 > 预算或时间到了 > 其他 > 只是某条没成"""
    def rank(error):
        code = (error or {}).get('code') or ''
        if not code:
            return 0
        if code in RISK:
            return 7
        if code in COOLDOWN:
            return 6
        if code == AUTH:
            return 5
        if code in LOCAL_QUOTA:
            return 4
        if code in ENDED:
            return 3
        return 1 if code in SOFT else 2
    ranked = [error for error in errors if rank(error)]
    return max(ranked, key=rank) if ranked else {}


def incident(state, platform, error):
    """平台要求验证：一般是预算减半、停 3 到 4 小时；上次出事后还没干净跑过一轮、24 小时内又出事，说明平台还盯着，
    不再减半，停一天。恢复后干净跑过再出事，按新的一次算。出事时的预算记为碰过的线，一周内最多涨回它的下一档；
    没恢复又出事只延长这条线的期限。只改状态，返回通知文字"""
    info = platform_state(state, platform)
    retry_after = int(error.get('retry_after') or 0)
    last = info['last_incident_at']
    recovered = last and any(entry['t'] > last and entry.get('clean') for entry in info['sessions'])
    recent = last and now() - last < DAY and not recovered
    before = info['budget']
    if recent:
        hold(info, max(retry_after, DAY + random.uniform(0, 3600)), '恢复后没跑通又被要求验证，停一天')
    else:
        info['budget'] = max(BUDGET_MIN, before // 2)
        hold(info, max(retry_after, 3 * 3600 + random.uniform(0, 3600)), '平台要求验证')
        line = max(BUDGET_MIN, before - BUDGET_STEP)
        info['ceiling'] = min(info['ceiling'], line) if ceiling_active(info) else line
    if info['ceiling'] is not None:
        info['ceiling_until'] = now() + CEILING_DAYS * DAY
    info['pause_reason'] = '恢复后没跑通又被要求验证，停一天' if recent else '平台要求验证'
    info['last_incident_at'] = now()
    state['incidents'].append({'time': now(), 'platform': platform, 'code': error.get('code'), 'budget': before})
    log('incident', platform=platform, code=error.get('code'), budget_before=before, budget_after=info['budget'], until=stamp(info['paused_until']))
    return f'{NAMES[platform]}要求验证，每轮预算 {before} → {info["budget"]}，暂停到 {stamp(info["paused_until"])}'


def lose_auth(state, platform):
    info = platform_state(state, platform)
    info['pause_reason'] = info['pause_reason'] if now() < info['paused_until'] else '登录失效，要重新扫码'
    if info['auth_lost']:  # 同一次掉线只提醒一次
        return None
    info['auth_lost'] = True
    state['incidents'].append({'time': now(), 'platform': platform, 'code': AUTH, 'budget': info['budget']})
    return f'{NAMES[platform]}的 CLI 登录失效了，需要重新扫码'


def ceiling_active(info):
    return info['ceiling'] is not None and now() < info['ceiling_until']


def adjust_budget(info):
    """加预算只有一条路：上次调整或出事以来有两个合格的活跃日（当天至少两轮干净、用量够一轮预算、干净的轮次有收获），
    且有一轮干净地把预算用完、还有词没搜完；一天最多加一次，校准期不加，出事后一周内不超过出事时的下一档"""
    start = max(info['last_adjustment_at'] or 0, info['last_incident_at'] or 0)
    if now() < (info.get('calibration_until') or 0) or now() - (info['last_adjustment_at'] or 0) < DAY:
        return
    days = {}
    for entry in info['sessions']:
        if entry['t'] > start and entry.get('clean'):
            days.setdefault(datetime.fromtimestamp(entry['t']).date(), []).append(entry)
    qualified = [day for day, entries in days.items()
                 if len(entries) >= 2 and sum(e['used'] for e in entries) >= info['budget']
                 and sum(e.get('new_relevant', 0) + e.get('processed', 0) for e in entries) > 0]
    wanted = any(e.get('exhausted') and e.get('pending') for entries in days.values() for e in entries)
    top = info['ceiling'] if ceiling_active(info) else BUDGET_MAX
    if len(qualified) >= 2 and wanted and info['budget'] < top:
        before = info['budget']
        info['budget'] = min(top, before + BUDGET_STEP)
        info['last_adjustment_at'] = now()
        log('budget-up', budget_before=before, budget_after=info['budget'], days=[str(day) for day in qualified])


def detail_due(meta):
    return (not meta.get('detail') and meta.get('detail_failures', 0) < MAX_TRIES
            and meta.get('detail_retry_at', 0) <= now() and meta.get('tries', 0) < MAX_TRIES and meta.get('next_try', 0) <= now())


def detail_result(session, identity, stdout, stop):
    """详情只接收目标作品。预算、验证或登录中断不扣单条重试次数。"""
    for row in parse_lines(stdout):
        if isinstance(row, dict) and row.get('id') == identity and not row.get('code'):
            return row
    if not stop:
        meta = session.state['items'][identity]
        attempts = meta.get('detail_failures', 0) + 1
        meta.update(detail_failures=attempts, detail_retry_at=now() + RETRY_DELAYS[min(attempts, len(RETRY_DELAYS)) - 1])
        log('detail-missing', platform=session.platform, session=session.id, id=identity, attempts=attempts)
    return None


def open_item(session, topic, keyword, record, relevance, cap=None):
    """点开一条：取详情（正文、字幕、媒体地址）并入材料，停一会儿，三成概率再翻一页评论"""
    pause(short=True)
    before = session.used
    stdout, stop = session.call(['collect', '--platform', session.platform, '--url', record['url'], '--format', 'json'], 600,
                                cap=cap, rows_from=parse_lines)
    detail = detail_result(session, record['id'], stdout, stop)
    if stop:
        raise stop
    if not detail:
        return
    meta, _ = archive(session.state, topic, keyword, detail, relevance, full=True)
    watch()
    if random.random() < READ_COMMENTS:
        pause(short=True)
        args = ['comments', '--platform', session.platform, '--source', record['url'], '--format', 'json']
        stdout, stop = session.call(args, 300, cap=None if cap is None else cap - (session.used - before))
        comments, _, _ = parse_page(stdout)
        if comments:
            lines = [f'- {c.get("author") or "匿名"}（赞 {c.get("likes", 0)}）：{(c.get("text") or "").strip()}' for c in comments]
            (Path(meta['folder']) / '评论.md').write_text('# 评论（第一页）\n\n' + '\n'.join(lines) + '\n', encoding='utf-8')
            meta['comments'] = True
        if stop:
            raise stop


def maybe_open(session, topic, keyword, scored, cap=None):
    """从这一页里挑几条点开：只挑够相关、还没拿到完整详情的"""
    candidates = [(value, record) for value, record in scored
                  if value >= OPEN and record.get('url') and detail_due(session.state['items'][record['id']])]
    for value, record in pick_weighted(candidates, random.choices(*OPEN_PER_PAGE)[0]):
        before = session.used
        try:
            open_item(session, topic, keyword, record, value, cap() if cap else None)
        finally:
            if cap:  # 点开中途被叫停也要扣掉推荐分支已经花的
                session.feed_left -= session.used - before


def file_cards(session, topic, keyword, rows, source='search'):
    """把一页卡片里相关的收进题目，返回 (打分后的卡片, 新增相关几条)"""
    scored, fresh_count = [], 0
    for record in rows:
        value = score(record, topic)
        scored.append((value, record))
        if value >= RELEVANT:
            _, fresh = archive(session.state, topic, keyword, record, value, source=source)
            if fresh:
                fresh_count += 1
                session.info['collected'] += 1
    session.new_relevant += fresh_count
    return scored, fresh_count


def search_keyword(session, topic, keyword):
    """先连着取完同一个词的列表，再开详情。单独的详情和评论命令会改变原页面及最近一份快照。"""
    cursor, low, gained = None, 0, 0
    pages = []
    try:
        for index in range(PAGES_PER_KEYWORD):
            if index:
                pause(short=True)
            args = ['search', '--platform', session.platform, '--format', 'json', '--cards', '--max-pages', '1', '--limit', '50']
            stdout, stop = session.call(args + (['--cursor', cursor] if cursor else ['--query', keyword]), 900)
            rows, cursor, more = parse_page(stdout)
            if stop and not rows:
                raise stop
            scored, new_relevant = file_cards(session, topic, keyword, rows)
            pages.append(scored)
            gained += new_relevant
            log('search', platform=session.platform, session=session.id, topic=topic['name'], keyword=keyword, page=index + 1,
                got=len(rows), new_relevant=new_relevant, relevant=sum(1 for v, _ in scored if v >= RELEVANT))
            if stop:
                raise stop
            low = low + 1 if not rows or new_relevant / len(rows) < LOW_YIELD else 0
            if not more or not cursor or gained >= ENOUGH_NEW or low >= 2:
                break
    finally:
        # 登录、占用或预算不足时，没搜成的词不能记成“搜过，零收获”
        if pages:
            searched(session.state, topic, session.platform, keyword, gained)
    for scored in pages:
        maybe_open(session, topic, keyword, scored)


def scroll_feed(session, topics):
    """刷一会儿首页推荐：整轮共用一份子预算（四分之一）和页数，推荐里点开的也从这里扣；
    和题目相关的收进题目（来源记“推荐”），够相关的点开；这一页没有相关的就不翻了"""
    try:
        cursor, pages = None, []
        while session.feed_pages > 0 and session.feed_left > 0:
            session.feed_pages -= 1
            before = session.used
            args = ['feed', '--platform', session.platform, '--format', 'json'] + (['--cursor', cursor] if cursor else [])
            stdout, stop = session.call(args, 300, cap=session.feed_left)
            session.feed_left -= session.used - before
            cards, cursor, _ = parse_page(stdout)
            best = {}
            for card in cards:
                value, topic = max(((score(card, topic), topic) for topic in topics), key=lambda pair: pair[0], default=(0, None))
                if value >= RELEVANT:
                    best.setdefault(topic['name'], (topic, []))[1].append(card)
            gained = sum(file_cards(session, topic, '首页推荐', rows, source='feed')[1] for topic, rows in best.values())
            log('feed', platform=session.platform, session=session.id, got=len(cards), relevant=sum(len(r) for _, r in best.values()), new_relevant=gained)
            if stop:
                raise stop
            pages.extend(best.values())
            if not best or not cursor:
                break
            if session.feed_pages and session.feed_left > 0:
                pause(short=True)
        for topic, rows in pages:
            maybe_open(session, topic, '首页推荐', [(score(card, topic), card) for card in rows], cap=lambda: session.feed_left)
    except BranchDone:
        return


def has_input(record):
    """转写有没有东西可用：平台字幕，或者拿过详情（媒体地址由 CLI 处理，过期时它会自己重取）"""
    return (record.get('subtitles') or {}).get('status') == 'available'


def refresh_candidates(session):
    """小红书优先给缺正文的图文一个位置。两类共用每轮上限，同分先看最近收的。"""
    picks = [(rid, meta) for rid, meta in session.state['items'].items()
             if meta['platform'] == session.platform and detail_due(meta) and meta.get('url') and meta.get('topics')
             and (meta.get('score') or 0) >= OPEN and (
                 (meta.get('type') == 'video' and not meta.get('transcript')) or
                 (session.platform == 'xhs' and meta.get('type') in ('note', 'normal')))]
    # 优先用近一天见过的链接。两类都有待补时各取一条，只有一类时用剩余名额。
    start = now()

    def priority(pair):
        meta = pair[1]
        seen = meta.get('last_seen', meta.get('collected_at', 0))
        return seen > start - DAY, meta['score'], seen

    notes, videos = [], []
    for rid, meta in sorted(picks, key=priority, reverse=True):
        group = videos if meta['type'] == 'video' else notes
        if len(group) >= REFRESH_PER_SESSION:
            continue
        record = load_record(meta)
        if not record or record.get('id') != rid:
            continue
        if group is videos:
            if not has_input(record):
                videos.append((rid, meta))
        elif not (record.get('text') or '').strip():
            notes.append((rid, meta))
    return (notes[:1] + videos + notes[1:])[:REFRESH_PER_SESSION]


def refresh(session):
    for rid, meta in refresh_candidates(session):
        if session.left() < 1 or now() >= session.stop_at:
            break
        pause(short=True)
        stdout, stop = session.call(['collect', '--platform', session.platform, '--url', meta['url'], '--format', 'json'], 600,
                                    rows_from=parse_lines)
        detail = detail_result(session, rid, stdout, stop)
        if detail and not stop:
            archive(session.state, {'name': meta['topics'][0]}, meta.get('keyword') or '', detail, meta['score'], full=True)
        log('refresh', platform=session.platform, session=session.id, id=rid, ok=bool(detail and not stop), reason=str(stop or ''))
        if stop:
            raise stop


def process(session):
    """整理已存的相关材料：视频转文字（有字幕直接用，没字幕的每轮限几条）、图多字少的识别图中文字；
    失败的 30 分钟、2 小时后再试，一共三次；被要求验证、额度或时间到了没跑到的不算失败"""
    session.begin_processing()
    refresh(session)
    items = [(rid, meta) for rid, meta in session.state['items'].items()
             if meta['platform'] == session.platform and (meta.get('score') or 0) >= RELEVANT
             and meta.get('tries', 0) < MAX_TRIES and meta.get('next_try', 0) <= now()]
    videos, galleries = [], []
    for rid, meta in sorted(items, key=lambda pair: -(pair[1].get('score') or 0)):
        if len(videos) >= PROCESS_PER_SESSION and len(galleries) >= PROCESS_PER_SESSION:
            break
        if meta.get('transcript') or meta.get('ocr'):
            continue
        if session.platform == 'xhs' and meta.get('type') in ('note', 'normal') and not meta.get('detail'):
            continue  # 卡片只有封面，不能据此判断整篇图文是否需要 OCR
        record = load_record(meta)
        if not record or record.get('id') != rid:
            continue
        if record.get('contentType') == 'video' and not meta.get('transcript') and len(videos) < PROCESS_PER_SESSION:
            if has_input(record):
                videos.append(record)
            elif meta.get('detail') and session.transcribe_left > 0:
                session.transcribe_left -= 1
                videos.append(record)
        elif (record.get('contentType') != 'video' and not meta.get('ocr') and len(galleries) < PROCESS_PER_SESSION
              and len(record.get('images') or []) >= 2 and len((record.get('text') or '').strip()) < 100):
            galleries.append(record)
    for kind, chosen, extra in (('transcribe', videos, []), ('ocr', galleries, ['--auto'])):
        if not chosen:
            continue
        pause(short=True)
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile('w', suffix='.json', dir=RUN_DIR, delete=False, encoding='utf-8') as stream:
            json.dump({'items': chosen}, stream, ensure_ascii=False)
            source = stream.name
        try:
            stdout, stop = session.call([kind, '--input', source, *extra], 1800, rows_from=parse_lines)
        finally:
            os.unlink(source)
        rows = [row for row in parse_lines(stdout) if isinstance(row, dict) and row.get('id')]
        done = store_processed(session.state, kind, rows)
        session.processed += len(done)
        attempted = {row['id'] for row in rows}
        for record in chosen:
            meta = session.state['items'][record['id']]
            # 明确试过没成的才算一次；中途停下没轮到的不扣次数
            if record['id'] not in done and (record['id'] in attempted or not stop):
                failure = next((row.get('code') for row in rows if row['id'] == record['id']), None)
                if failure in ('unavailable', 'expired'):
                    meta['detail'] = False  # 媒体地址缺了或过期，下次先重新点开补全
                # 视频本身没有音轨，再试也一样，直接不再转写
                meta['tries'] = MAX_TRIES if failure == 'no_audio' else meta.get('tries', 0) + 1
                meta['next_try'] = now() + RETRY_DELAYS[min(meta['tries'], len(RETRY_DELAYS)) - 1]
        log(kind, platform=session.platform, session=session.id, asked=len(chosen), done=len(done))
        if stop:
            raise stop


def store_processed(state, kind, rows):
    done = set()
    for row in rows:
        meta = state['items'].get(row.get('id'))
        if not meta or row.get('code'):
            continue
        folder = Path(meta['folder'])
        transcript = row.get('transcript') if kind == 'transcribe' else None
        ocr = row.get('ocr') if kind == 'ocr' else None
        if transcript and transcript.get('text'):
            segments = transcript.get('segments') or []
            body = '\n'.join(f'[{clock(s.get("start"))}] {s.get("text", "").strip()}' for s in segments) or transcript['text']
            source = '平台字幕' if transcript.get('source') == 'subtitle' else '语音转写'
            folder.mkdir(parents=True, exist_ok=True)
            (folder / '文字稿.md').write_text(f'# 文字稿（{source}）\n\n{body}\n', encoding='utf-8')
            meta['transcript'] = True
            done.add(row['id'])
        elif ocr and ocr.get('text'):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / '图中文字.md').write_text(f'# 图中文字\n\n{ocr["text"].strip()}\n', encoding='utf-8')
            meta['ocr'] = True
            done.add(row['id'])
    return done


def topics_for(config, platform):
    return [topic for topic in config.get('topics', []) if platform in topic.get('platforms', config.get('platforms', []))]


def check_auth(state, platform):
    """掉了登录的平台，到点只查一下登录状态（不搜不点）；登上了只清掉登录这一项，别的暂停不动"""
    _, stdout, error = run_cli(['auth', 'status', '--platform', platform], 120)
    info = platform_state(state, platform)
    if error.get('code') in RISK:
        message = incident(state, platform, error)
        save_json(STATE, state)
        notify(message)
        return False
    rows = parse_lines(stdout)
    if rows and isinstance(rows[0], dict) and rows[0].get('authenticated'):
        info['auth_lost'] = False
        if info['pause_reason'].startswith('登录失效'):
            info['pause_reason'] = ''
        log('auth-back', platform=platform)
        return True
    return False


def run_platform(state, config, platform):
    """一个平台的一轮“刷手机”：先刷不刷首页、搜哪几个词、点开哪几条都随机，做到预算或时间用完为止"""
    info = platform_state(state, platform)
    info['last_run'] = now()
    if now() < info['paused_until']:
        return log('skip', platform=platform, reason=info['pause_reason'], until=stamp(info['paused_until']))
    if in_quiet(config, datetime.now()):
        return log('skip', platform=platform, reason='静默时段')
    if info['auth_lost'] and not check_auth(state, platform):
        return log('skip', platform=platform, reason='登录失效，要重新扫码')
    left_today = DAY_MAX - used_today(info)
    if left_today < BUDGET_MIN:
        return log('skip', platform=platform, reason='近 24 小时访问动作到了硬上限', used=DAY_MAX - left_today)
    calibrating = now() < (info['calibration_until'] or 0) and info['calibration_left'] is not None
    if calibrating and info['calibration_left'] < BUDGET_MIN:
        return log('skip', platform=platform, reason='迁移后的校准期额度用完')
    topics = topics_for(config, platform)
    if not topics:
        return
    adjust_budget(info)
    budget = min(info['budget'], left_today, info['calibration_left'] if calibrating else math.inf)
    session = Session(state, config, platform, int(budget), calibrating)
    keywords = [(topic, keyword) for topic in topics for keyword in pick_keywords(state, topic, platform)]
    random.shuffle(keywords)
    try:
        if random.random() < FEED_FIRST:
            scroll_feed(session, topics)
            pause(short=True)
        for index, (topic, keyword) in enumerate(keywords):
            if index:
                pause()
            try:
                search_keyword(session, topic, keyword)
            except Stop:
                # 预算在还有词没搜时用完，说明需求还在，可以作为加预算的依据
                session.pending = session.exhausted and index < len(keywords) - 1
                raise
            if random.random() < FEED_AGAIN:
                pause(short=True)
                scroll_feed(session, topics)
    except Stop as stop:
        session.reason = str(stop)
    if not session.failed:
        # 预算或时间到了照样整理，整理有单独留的一点预算，多数只用平台字幕和 CDN
        try:
            process(session)
        except Stop as stop:
            if session.failed or not session.reason:
                session.reason = str(stop)
    # 由 CLI 的空闲计时器释放，避免在本轮结束时关掉用户中途接手的窗口
    clean = not session.failed and not session.unknown and session.used > 0
    if clean:
        info['failures'] = 0
    info['sessions'] = [e for e in info['sessions'] if now() - e['t'] < 7 * DAY] + [{
        't': now(), 'used': session.used, 'unknown': session.unknown, 'new_relevant': session.new_relevant,
        'processed': session.processed, 'exhausted': session.exhausted, 'pending': session.pending,
        'reason': session.reason, 'clean': clean,
    }]
    info['sessions_run'] += 1
    log('session', platform=platform, session=session.id, budget=session.budget, used=session.used, unknown=session.unknown,
        new_relevant=session.new_relevant, processed=session.processed, exhausted=session.exhausted, pending=session.pending,
        reason=session.reason, clean=clean)
    return session.retry_at


def occupied(platform):
    """只读本机状态。定时任务不接管已有的默认窗口，无法确认时也让位。"""
    code, stdout, _ = run_cli(['session', 'status'], 60)
    try:
        windows = json.loads(stdout)
    except ValueError:
        windows = None
    if code or not isinstance(windows, list) or not all(isinstance(w, dict) for w in windows):
        return '无法确认采集窗口状态'
    if any(w.get('platform') == platform and w.get('profile') == 'default' and w.get('alive') for w in windows):
        return '已有采集窗口'
    return None


def schedule_next(info, config, retry_at=None):
    """这个平台下一轮的时间：头几轮 30 到 60 分钟，之后中位 2.4 小时、夹在 1.5 到 4 小时；落进静默时段就挪到结束后"""
    if retry_at is not None:
        moment = datetime.fromtimestamp(retry_at)
    else:
        if info['sessions_run'] < EARLY_SESSIONS:
            delay = random.uniform(30, 60) * 60
        else:
            delay = min(max(random.lognormvariate(math.log(2.4 * 3600), 0.3), 1.5 * 3600), 4 * 3600)
        moment = datetime.now() + timedelta(seconds=delay)
    if in_quiet(config, moment):
        end = moment.replace(hour=config['quiet_hours'][1], minute=0, second=0)
        if end <= moment:
            end += timedelta(days=1)
        moment = end + timedelta(minutes=random.uniform(5, 50))
    info['next_run_at'] = max(moment.timestamp(), info['paused_until'])
    if info['calibration_left'] is not None and info['calibration_left'] < BUDGET_MIN:
        info['next_run_at'] = max(info['next_run_at'], info['calibration_until'] or 0)


def run_due(state, config, only=None, manual=False):
    """跑到点的平台；手动 now 不看时间，但暂停、静默时段和上限照样遵守，只改被跑平台的下次时间"""
    platforms = [p for p in config.get('platforms', []) if p in NAMES and (not only or p == only)]
    due = [p for p in platforms if manual or now() >= platform_state(state, p)['next_run_at']]
    random.shuffle(due)
    for index, platform in enumerate(due):
        if index:
            pause()
        info = platform_state(state, platform)
        retry_at = None
        try:
            if not manual and now() >= info['paused_until'] and not in_quiet(config, datetime.now()):
                reason = occupied(platform)
                if reason:
                    log('skip', platform=platform, reason=reason)
                    info['next_run_at'] = now() + 900
                    continue
            retry_at = run_platform(state, config, platform)
        except OSError as error:
            # 多半是状态存不下：不能再继续跑，免得记不住预算和暂停
            log('crash', platform=platform, error=f'{type(error).__name__}: {error}'[:300])
            raise SystemExit(f'存状态失败：{error}')
        except Exception as error:  # 单个平台出错不影响其他平台，记下来早上看；已有的更长暂停不缩短
            log('crash', platform=platform, error=f'{type(error).__name__}: {error}'[:300])
            info['failures'] += 1
            hold(info, min(30 * 2 ** (info['failures'] - 1), 8 * 60) * 60, f'脚本出错（{type(error).__name__}）')
        schedule_next(info, config, retry_at)
        state['batches'] += 1
        save_json(STATE, state)
    if due:
        everyone = [p for p in config.get('platforms', []) if p in NAMES]
        state['next_run_at'] = min(platform_state(state, p)['next_run_at'] for p in everyone)
        save_json(STATE, state)
        write_reports(state, config)


# ---------- 汇总 ----------

def outcome(code):
    if not code:
        return '成功'
    if code in RISK:
        return '平台验证'
    if code in COOLDOWN:
        return '冷却中'
    if code == AUTH:
        return '掉登录'
    if code in LOCAL_QUOTA:
        return '本机额度'
    if code in LOCAL_BUSY:
        return '休息或占用'
    if code in ENDED:
        return '预算或时间到'
    return '部分没成' if code in SOFT else '其他'


def clue_rows():
    """新策略下各类动作的结果分布（描述性统计，不直接下因果结论），按开始时间分时段；坏行跳过并计数"""
    table, broken_lines, legacy = {}, 0, 0
    try:
        lines = LOG.read_text(encoding='utf-8').splitlines()
    except OSError:
        return {}, 0, 0
    for line in lines:
        try:
            event = json.loads(line)
            if not isinstance(event, dict):
                raise ValueError
            if event.get('event') == 'search' and event.get('policy') != POLICY:
                legacy += 1
            if event.get('event') != 'action' or event.get('policy') != POLICY:
                continue
            moment = datetime.fromisoformat(event.get('started') or event['time'])
        except (ValueError, KeyError, TypeError):
            broken_lines += 1
            continue
        hour = '凌晨' if moment.hour < 7 else '上午' if moment.hour < 12 else '下午' if moment.hour < 18 else '晚上'
        route = {'human': '页面', 'api': '接口'}.get(event.get('browse'), '未记录')
        row = table.setdefault(event.get('platform'), {}).setdefault((event.get('action') or '?', route, hour), {})
        key = outcome(event.get('code'))
        row[key] = row.get(key, 0) + 1
    return table, broken_lines, legacy


def write_reports(state, config):
    items = state['items']
    day = now() - DAY
    results = []
    lines = ['# 定时检索汇总', '', f'更新：{stamp()} · 累计调度 {state["batches"]} 次 · 下次计划约 {stamp(state.get("next_run_at"))}', '',
             '| 平台 | 每轮预算 | 近 24 小时动作 | 累计材料 | 近 24 小时新增 | 下一轮 | 状态 |', '| --- | --- | --- | --- | --- | --- | --- |']
    for platform in config.get('platforms', []):
        if platform not in NAMES:
            continue
        info = platform_state(state, platform)
        materials = [meta for meta in items.values() if meta['platform'] == platform]
        recent = sum(meta['collected_at'] > day for meta in materials)
        details, transcripts, ocr = (sum(bool(meta.get(k)) for meta in materials) for k in ('detail', 'transcript', 'ocr'))
        last = info['sessions'][-1] if info['sessions'] else None
        summary = (f"{stamp(last['t'])} · 新增 {last.get('new_relevant', 0)} · 整理 {last.get('processed', 0)} · "
                   f"{last.get('reason') or '完成'}") if last else '尚无记录'
        results.append(f'| {NAMES[platform]} | {len(materials)} | {details} | {transcripts} | {ocr} | {summary} |')
        if info['auth_lost']:
            status = '登录失效，要重新扫码'
        elif now() < info['paused_until']:
            status = f'暂停到 {stamp(info["paused_until"])}：{info["pause_reason"]}'
        elif now() < (info['calibration_until'] or 0) and info['calibration_left'] is not None:
            status = f'校准期，还能用 {info["calibration_left"]} U'
        else:
            status = '正常'
        top = '（到顶）' if info['budget'] >= BUDGET_MAX else ''
        if ceiling_active(info):
            top = f'（{stamp(info["ceiling_until"])} 前最多 {info["ceiling"]}）'
        lines.append(f'| {NAMES[platform]} | {info["budget"]} U{top} | {used_today(info)} / {DAY_MAX} | {len(materials)} | {recent} | {stamp(info["next_run_at"])} | {status} |')
    lines += ['', 'U 是访问动作：经节流放行的一次打开首页、搜索页、详情、评论页、推荐页各记 1；下载图片视频走 CDN，不算', '',
              '## 归档与整理', '', '| 平台 | 归档 | 已取详情 | 文字稿 | 图中文字 | 最近一轮 |',
              '| --- | --- | --- | --- | --- | --- |', *results, '',
              '归档包含列表卡片。同一条作品可同时有详情和文字稿，各列不能相加。', '', '## 题目', '']
    for topic in config.get('topics', []):
        count = sum(1 for meta in items.values() if topic['name'] in meta.get('topics', []))
        words = bank(state, topic)
        grown = sum(1 for e in words.values() if e['source'] != 'seed')
        fresh = sum(1 for e in words.values() if not e['last'])
        lines.append(f'- [{topic["name"]}]({safe_name(topic["name"], 40)}/索引.md)：{count} 条 · 词库 {len(words)} 个（长出来的 {grown}，还没搜过的 {fresh}）')
    lines += ['', '## 最近的异常记录（含已恢复）', '']
    incidents = state['incidents'][-10:]
    lines += [f'- {stamp(i["time"])} {NAMES.get(i["platform"], i["platform"])}：{i["code"]}' for i in reversed(incidents)] or ['- 暂时没有']
    table, broken_lines, legacy = clue_rows()
    lines += ['', '## 各类动作的结果', '', f'只统计第 {POLICY} 版策略（之前的 {legacy} 次搜索不混进来），按开始时间分时段；只是描述，不直接说明因果', '']
    for platform in config.get('platforms', []):
        rows = table.get(platform) or {}
        if not rows or platform not in NAMES:
            continue
        lines += [f'### {NAMES[platform]}', '', '| 动作 | 方式 | 时段 | 结果 |', '| --- | --- | --- | --- |']
        for (action, route, hour), counts in sorted(rows.items()):
            lines.append(f'| {action} | {route} | {hour} | {" · ".join(f"{key} {value}" for key, value in sorted(counts.items()))} |')
        lines.append('')
    if broken_lines:
        lines.append(f'日志里有 {broken_lines} 行读不了，已跳过')
    lines += ['', '逐条明细在 `_运行/runs.jsonl`，题目在 `题目.json`', '']
    REPORT.write_text('\n'.join(lines), encoding='utf-8')
    for topic in config.get('topics', []):
        folder = ROOT / safe_name(topic['name'], 40)
        rows = sorted((meta for meta in items.values() if topic['name'] in meta.get('topics', [])), key=lambda m: m['collected_at'], reverse=True)
        if not rows:
            continue
        folder.mkdir(parents=True, exist_ok=True)
        body = [f'# {topic["name"]}', '', f'关键词：{"、".join(topic.get("keywords") or [])} · 共 {len(rows)} 条，新的在前', '']
        for meta in rows:
            relative = Path(os.path.relpath(meta['folder'], folder))
            marks = ''.join([' 🎙️' if meta.get('transcript') else '', ' 🖼️' if meta.get('ocr') else '', ' 💬' if meta.get('comments') else '',
                             ' 📌' if meta.get('source') == 'feed' else ''])
            body.append(f'- {NAMES[meta["platform"]]} · [{meta["title"] or "无标题"}]({relative.as_posix().replace(" ", "%20")}/正文.md) · {meta["author"]}{marks} · [原文]({meta["url"]})')
        (folder / '索引.md').write_text('\n'.join(body) + '\n\n🎙️ 有文字稿 · 🖼️ 有图中文字 · 💬 有评论 · 📌 来自首页推荐\n', encoding='utf-8')


# ---------- 入口 ----------

def install():
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    env = {'TOPIC_ROOT': str(ROOT), 'PATH': '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin'}
    # 手动跑和定时跑要用同一个 CLI、同一份登录和节流状态
    for key in ('MEDIACRAWLER_CLI', 'MEDIACRAWLER_DATA_DIR'):
        if os.environ.get(key):
            env[key] = os.environ[key]
    plist = {
        'Label': LABEL, 'ProgramArguments': [sys.executable, str(Path(__file__).resolve()), 'tick'],
        'StartInterval': 900, 'RunAtLoad': True, 'EnvironmentVariables': env,
        'StandardOutPath': str(RUN_DIR / 'launchd.log'), 'StandardErrorPath': str(RUN_DIR / 'launchd.log'),
    }
    PLIST.write_bytes(plistlib.dumps(plist))
    subprocess.run(['launchctl', 'bootout', f'gui/{os.getuid()}/{LABEL}'], capture_output=True)
    subprocess.run(['launchctl', 'bootstrap', f'gui/{os.getuid()}', str(PLIST)], check=True)
    print(f'已挂上定时任务，每 15 分钟检查一次：{PLIST}')


def uninstall():
    subprocess.run(['launchctl', 'bootout', f'gui/{os.getuid()}/{LABEL}'], capture_output=True)
    PLIST.unlink(missing_ok=True)
    print('已摘掉定时任务')


def load_all():
    """读题目和状态并校验，不合法就停；状态没有就新建，旧版本整体迁移后马上存一次"""
    if not CONFIG.exists():
        save_json(CONFIG, DEFAULT_CONFIG)
    config = load_strict(CONFIG, DEFAULT_CONFIG)
    try:
        validate_config(config)
    except ValueError as error:
        broken(CONFIG, error)
    raw = load_strict(STATE, None)
    try:
        state = migrate(validate_state(raw), config.get('platforms', [])) if raw is not None else fresh_state()
    except (ValueError, KeyError, TypeError) as error:
        broken(STATE, error)
    save_json(STATE, state)
    for name in (STATE.name, CONFIG.name):
        (RUN_DIR / f'{name}.broken').unlink(missing_ok=True)
    return config, state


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
    with (RUN_DIR / 'lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # 上一轮还在跑
        config, state = load_all()
        if options.command == 'report':
            return write_reports(state, config)
        if options.command == 'tick' and in_quiet(config, datetime.now()):
            return
        run_due(state, config, options.platform, manual=options.command == 'now')


if __name__ == '__main__':
    main()
