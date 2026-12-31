import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Optional

import typer
from mediacrawler_cli.runtime import CLIError, run, recover
from mediacrawler_cli.state import PLATFORMS, paths
from desktop.health import POLICY

app = typer.Typer(help='独立采集 CLI，结果输出 stdout，登录提示输出 stderr', no_args_is_help=True)
auth = typer.Typer(no_args_is_help=True)
session = typer.Typer(no_args_is_help=True)
app.add_typer(auth, name='auth')
app.add_typer(session, name='session')
creator = typer.Typer(no_args_is_help=True, help='搜索博主并翻页采集其主页作品；posts 支持 dy、bili、xhs、zhihu，search 支持 dy、bili、xhs')
app.add_typer(creator, name='creator')
rate = typer.Typer(no_args_is_help=True, help='查看访问额度')
app.add_typer(rate, name='rate')


@rate.command('status')
def rate_status(platform: Optional[str] = typer.Option(None, help='不传时列出所有平台')):
    """各平台 10 分钟额度的已用和剩余，以及冷却秒数；抖音另有连续逛了多久、今天做了多少动作；只读本地状态，不发请求、不占额度"""
    from desktop.browse.stroll import Stroll
    from desktop.pacing import quota
    if platform and platform not in PLATFORMS:
        raise typer.BadParameter('平台：' + ', '.join(PLATFORMS))
    for name in [platform] if platform else PLATFORMS:
        extra = {'stroll': Stroll(name).status()} if name == 'dy' else {}
        typer.echo(json.dumps({**quota(name), **extra}, ensure_ascii=False))


def skill_path():
    """技能文档只在 docs/ 维护一份，打包时作为数据文件带进去，源码和打包版都从资源根目录读"""
    root = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
    return root / 'docs' / 'skill.md'


skill = typer.Typer(help='配套的 Agent 技能：install 装一个引导技能，show 输出完整用法')
app.add_typer(skill, name='skill')
SKILL_MARK = '<!-- mediacrawler-skill -->'
SKILL_BOOT = """---
name: mediacrawler
description: 用 mediacrawler 命令从抖音、小红书、B 站等平台采集真实用户内容，整理成专题文档（旅行攻略、选购对比、经验整理），也管本机的定时检索。需要多平台一手评价、价格、避坑、图片视频，或用户问定时检索怎么样、要现在跑一轮、加一个专题时使用
---
{mark}

# mediacrawler 多平台采集

**每个会话第一次用之前，先运行 `mediacrawler skill show` 读完整用法**（先问收多少、两种用法、节流、遇到验证怎么办、定时检索），再动手；参数看 `mediacrawler <命令> --help`
"""


def skill_home():
    return Path.home() / '.agents' / 'skills' / 'mediacrawler'


def skill_links():
    """各家 agent 找技能的位置；~/.agents/skills 本身就是 Codex 等读的位置"""
    return [Path.home() / '.claude' / 'skills' / 'mediacrawler']


def ours(path):
    try:
        return SKILL_MARK in (path / 'SKILL.md').read_text(encoding='utf-8')
    except OSError:
        return False


@skill.callback(invoke_without_command=True)
def skill_default(context: typer.Context, output: Optional[str] = typer.Option(None, '--output', help='兼容旧用法：把完整用法写到这个文件')):
    """不带子命令时输出完整用法，同 skill show"""
    if context.invoked_subcommand is None:
        skill_show(output)


@skill.command('show')
def skill_show(output: Optional[str] = typer.Option(None, '--output', help='写到这个文件；不传就输出到 stdout')):
    """输出完整用法：怎么用这套命令做多平台采集和专题调研，跟着应用版本走"""
    source = skill_path()
    if not source.is_file():
        typer.echo(json.dumps({'code': 'SKILL_MISSING', 'message': '找不到技能文档，请从源码仓库或打包版运行', 'retryable': False}, ensure_ascii=False), err=True)
        raise typer.Exit(5)
    text = source.read_text(encoding='utf-8')
    if not output:
        typer.echo(text, nl=False)
        return
    target = Path(output).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')
    typer.echo(str(target), err=True)


@skill.command('install')
def skill_install():
    """装引导技能到 ~/.agents/skills/mediacrawler，并给 Claude Code 链接一份；别人的同名技能不覆盖"""
    home = skill_home()
    if home.exists() and not ours(home):
        typer.echo(json.dumps({'code': 'SKILL_CONFLICT', 'message': f'{home} 已有别的同名技能，未作更改', 'retryable': False}, ensure_ascii=False), err=True)
        raise typer.Exit(5)
    home.mkdir(parents=True, exist_ok=True)
    (home / 'SKILL.md').write_text(SKILL_BOOT.format(mark=SKILL_MARK), encoding='utf-8')
    linked, skipped = [], []
    for link in skill_links():
        if link.is_symlink() and link.resolve() == home.resolve():
            linked.append(str(link))
            continue
        if link.exists() or link.is_symlink():
            skipped.append(str(link))  # 已有别的东西，不动
            continue
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(os.path.relpath(home, link.parent))
        linked.append(str(link))
    typer.echo(json.dumps({'installed': str(home), 'linked': linked, 'skipped': skipped}, ensure_ascii=False))


@skill.command('remove')
def skill_remove():
    """移除引导技能和链接；只删自己装的"""
    home = skill_home()
    removed = []
    for link in skill_links():
        if link.is_symlink() and link.resolve() == home.resolve():
            link.unlink()
            removed.append(str(link))
    if ours(home):
        (home / 'SKILL.md').unlink()
        try:
            home.rmdir()
        except OSError:
            pass
        removed.append(str(home))
    typer.echo(json.dumps({'removed': removed}, ensure_ascii=False))


# 排队太久宁可立刻报错，调用方按 retry_after 决定等不等，比闷头卡住好
DEFAULT_MAX_WAIT = 3
MAX_WAIT = typer.Option(DEFAULT_MAX_WAIT, '--max-wait', min=0, max=600,
                        help='单次最多排队多少秒，包括等 10 分钟额度恢复。开始前超过返回 RATE_WAIT_EXCEEDED，开始后额度用满且超过返回 RATE_LIMITED，都带 retry_after；要小于 --timeout')
ACTION_BUDGET = typer.Option(None, '--action-budget', min=1, help='这次最多放行几次访问动作（经节流的一次搜索页、详情、评论页等记 1），用完返回 BUDGET_EXHAUSTED；结束时 stderr 的 run-summary 给出实际用量')
STOP_AT = typer.Option(None, '--stop-at', min=0, help='截止时刻（Unix 秒），过了就不再发起新的访问、排队排到它之后也不发，返回 DEADLINE_REACHED；定时任务用来守住静默时段和单轮时长')
CLOSE = typer.Option(False, '--close', help='做完就关掉浏览器；默认留着给下一条命令接着用，空闲约 10 分钟自动关')
HEADLESS = typer.Option(False, '--headless', help='用无头浏览器（没有显示器的环境才用）；默认是放在屏幕角落的普通 Chrome 窗口')
BROWSE = typer.Option('auto', '--browse', help='human 像人一样操作页面，数据从页面自己加载的结果里读，慢一些；api 直接取接口，急用时选；默认 auto：抖音看推荐、作品、评论、博主走页面，其余走接口。实际走法见 stderr 的 run-summary')
NO_THROTTLE = typer.Option(False, '--no-throttle', help='跳过本地节流直接请求，可能触发平台验证，只在排查时手动使用')


def valid_quality(quality):
    return quality in ('best', 'worst') or bool(re.fullmatch(r'[1-9][0-9]{1,4}p', quality))


def profile_busy_message(platform, profile, data_dir=None):
    from mediacrawler_cli.runtime import running
    now = running(data_dir, platform, profile)
    doing = f'正在{now["action"]}，已经 {now["seconds"]} 秒' if now else '正在使用中'
    return f'{platform}/{profile} {doing}；一次只做一件事，请稍后再试，愿意等可以加 --lock-timeout 秒数'


def invoke(action, platform, profile='default', data_dir=None, **options):
    if platform not in PLATFORMS and not (action == 'download' and platform == 'direct'):
        raise typer.BadParameter('平台：' + ', '.join(PLATFORMS))
    request = dict(action=action, platform=platform, profile=profile, data_dir=data_dir,
                   mode='search', query='', limit=5, comments=False, replies=False,
                   qr='terminal', login_timeout=300, timeout=900,
                   non_interactive=False, lock_timeout=0, format='jsonl',
                   max_wait=DEFAULT_MAX_WAIT, no_throttle=False, browse='auto', action_budget=None, stop_at=None, close=False, headless=False)
    request.update(options)
    if request['max_wait'] > DEFAULT_MAX_WAIT and request['max_wait'] >= request['timeout']:
        raise typer.BadParameter('--timeout 要大于 --max-wait，否则排队途中任务就超时了')
    if not request['non_interactive']:
        # 需要扫码时等待算在总时限里，总时限不能比扫码等待还短
        request['timeout'] = max(request['timeout'], request['login_timeout'] + 60)
    if request['replies'] and not request['comments']:
        raise typer.BadParameter('--replies 要和 --comments 一起用')
    if request['browse'] not in ('auto', 'api', 'human'):
        raise typer.BadParameter('--browse 是 auto、api 或 human')
    if request['browse'] == 'human' and (platform != 'dy' or request['headless']):
        raise typer.BadParameter('--browse human 目前只支持抖音，并且要有窗口（不能加 --headless）')
    if request['no_throttle']:
        typer.echo('已跳过本地节流，这次请求可能触发平台验证', err=True)
    if request['qr'] not in ('terminal', 'image', 'browser') or request['format'] not in ('json', 'jsonl'):
        raise typer.BadParameter('login-mode 必须是 terminal/image/browser；format 必须是 json/jsonl')
    try:
        return run(request)
    except CLIError as error:
        if action == 'check' and error.code != 'CHECK_FAILED':
            typer.echo(json.dumps({'type': 'platform', 'platform': platform, 'status': 'failed', 'policy': {**POLICY, 'qr_timeout_ms': options.get('qr_timeout_ms', POLICY['qr_timeout_ms'])},
                                  'error': {'code': 'TIMEOUT' if error.code == 'TASK_TIMEOUT' else 'UNKNOWN',
                                            'stage': 'worker', 'cause': error.code, 'retryable': True}}))
        messages = {'SEARCH_VERIFICATION_REQUIRED': '平台要求验证，访问已暂停，请按 retry_after 秒后再试', 'RATE_WAIT_EXCEEDED': '排队时间超过 --max-wait，请按 retry_after 秒后再试，或调大 --max-wait', 'RATE_LIMITED': '操作太频繁，请按 retry_after 秒后再试，或调大 --max-wait', 'RATE_COOLDOWN': '平台要求过验证，冷却中，请按 retry_after 秒后再试', 'INVALID_CURSOR': '翻页游标无效，请从第一页重新开始', 'INVALID_CREATOR': '请使用博主主页链接、sec_uid 或名称', 'CREATOR_NOT_FOUND': '没有完全匹配的博主，可参考 candidates 改用 sec_uid', 'CREATOR_AMBIGUOUS': '有多位同名博主，请从 candidates 选择 sec_uid', 'CREATOR_PRIVATE': '这位博主的作品不公开', 'UNSUPPORTED_PLATFORM': '该平台暂不支持博主能力', 'PARTIAL_RESULT': '只取得部分结果，失败原因见各条的 code；有 next_cursor 时可稍后继续', 'ffmpeg_required': '需要先安装 FFmpeg', 'stt_incomplete': '语音转写模型不完整，运行 transcribe --check 查看缺什么', 'stt_unavailable': '本机没有可用的语音转写服务，运行 transcribe --check 查看', 'stt_busy': '语音转写服务正忙，请稍后再试', 'quality_unavailable': '没有所选画质', 'ocr_unavailable': '当前环境没有 OCR 依赖', 'video': '视频请用 transcribe 转文字', 'no_images': '这条作品没有图片', 'no_text': '图片里没有识别到文字', 'PROFILE_BUSY': profile_busy_message(platform, profile, data_dir), 'CANCELLED': '已停下，拿到的结果照常输出', 'TASK_TIMEOUT': f'到了最长工作时长（{request["timeout"]:g} 秒），已停下，拿到的结果照常输出；要跑更久就调大 --timeout', 'OUTPUT_ERROR': '无法写入输出目录，请检查路径、权限和磁盘空间；已采结果仍输出到 stdout', 'STORAGE_ERROR': '无法写入工作缓存，请检查权限和磁盘空间', 'REMOTE_LOGOUT_UNCONFIRMED': '仅清除了本地登录态，未能确认平台登出', 'RECOVERY_REQUIRED': '请运行 session recover 检查占用', 'QR_DECODE_FAILED': '二维码无法解码，请改用 --login-mode image', 'QR_UNAVAILABLE': '未找到二维码，请显式使用 --login-mode browser 或运行 check', 'AUTH_REQUIRED': '请先运行 auth login，或移除 --non-interactive', 'VERIFICATION_REQUIRED': '平台要求验证，请显式使用 --login-mode browser 完成验证'}
        message = messages.get(error.code) or error.detail or error.code
        typer.echo(json.dumps({'code': error.code, 'message': message,
                               **({'detail': error.detail} if error.detail and error.detail != message else {}),
                               'retryable': error.code in ('PROFILE_BUSY', 'WINDOW_IN_USE', 'RESTING', 'NOT_REACHED', 'PLATFORM_ERROR', 'PARTIAL_RESULT', 'stt_busy', 'SEARCH_VERIFICATION_REQUIRED', 'RATE_LIMITED', 'RATE_WAIT_EXCEEDED', 'RATE_COOLDOWN'), 'run_id': error.run_id,
                               **({'candidates': error.candidates} if error.candidates else {}),
                               **({'retry_after': error.retry_after} if error.retry_after else {})}, ensure_ascii=False), err=True)
        raise typer.Exit({'AUTH_REQUIRED': 3, 'PROFILE_BUSY': 4, 'WINDOW_IN_USE': 4, 'TASK_TIMEOUT': 6, 'CANCELLED': 130}.get(error.code, 5))
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None


@app.command()
def collect(platform: str = typer.Option(...), query: Optional[str] = None, url: Optional[str] = None,
            limit: int = typer.Option(5, min=1, max=100), profile: str = 'default', data_dir: Optional[str] = None,
            non_interactive: bool = False, qr: str = typer.Option('terminal', '--login-mode', '--qr', help='terminal 终端二维码 / image 图片二维码 / browser 临时浏览器扫码；始终静音'),
            login_timeout: int = typer.Option(300, min=1), timeout: int = typer.Option(900, min=1),
            lock_timeout: float = typer.Option(0, min=0, max=300), format: str = 'jsonl',
            save: bool = False, output_dir: Optional[str] = None, comments: bool = False, replies: bool = False,
            quality: str = typer.Option('best', help='推荐画质：best、worst 或具体高度如 720p；保留全部候选，指定档位缺失不静默降级'),
            media: bool = typer.Option(True, '--media/--no-media', help='默认补齐媒体、字幕、章节等能力；--no-media 只要列表字段，B站能省额度'),
            include_source: bool = typer.Option(False, help='附带上游标准化作品字段（不是账号信息或完整 HTTP 响应）'),
            action_budget: Optional[int] = ACTION_BUDGET, stop_at: Optional[float] = STOP_AT, close: bool = CLOSE, headless: bool = HEADLESS, browse: str = BROWSE, max_wait: float = MAX_WAIT, no_throttle: bool = NO_THROTTLE, verbose: bool = typer.Option(False, '--verbose', '-v', help='额外阶段日志写到 stderr，不改变 JSON 结果')):
    """采集作品，默认返回完整能力与字幕正文，不自动下载视频、音频和图片

    示例：collect --platform bili --query Claude --limit 5 --quality worst

    画质候选取决于作品及账号权限，不保证列出平台所有版本，地址可用性未逐一探测
    best/worst 按已知分辨率选择；竖屏按短边匹配 720p 等档位
    B站支持分轨候选；抖音/小红书/快手/微博取详情内候选；知乎视频/贴吧尽力提取
    默认补查平台字幕、章节、音频资源、预览图、图片规格与分 P；平台特有信息放 extra
    能力统一包含 status/items；未实现为 not_requested，未返回为 not_provided，失败保留正文
    """
    if not valid_quality(quality):
        raise typer.BadParameter('--quality 使用 best、worst 或如 720p')
    if bool(query) == bool(url):
        raise typer.BadParameter('--query 与 --url 必须且只能提供一个')
    options = dict(locals())
    options.pop('url')
    options.update(query=query or url, mode='link' if url else 'search')
    invoke('collect', **options)


def creator_platform(platform, supported=None):
    from desktop.paging import CREATOR_PLATFORMS, CREATOR_SEARCH_PLATFORMS, PAGED_SEARCH_PLATFORMS
    supported = {'posts': CREATOR_PLATFORMS, 'search': PAGED_SEARCH_PLATFORMS}.get(supported, CREATOR_SEARCH_PLATFORMS)
    if platform not in supported:
        raise typer.BadParameter('当前支持：' + ', '.join(supported))


@creator.command('search')
def creator_search(query: str = typer.Option(..., help='博主名称或关键词'), platform: str = 'dy',
                   limit: int = typer.Option(10, min=1, max=50), cursor: Optional[str] = typer.Option(None, help='上一次输出的 next_cursor'),
                   profile: str = 'default', data_dir: Optional[str] = None, non_interactive: bool = False,
                   qr: str = typer.Option('terminal', '--login-mode', '--qr', help='terminal / image / browser'),
                   login_timeout: int = typer.Option(300, min=1), timeout: int = typer.Option(180, min=1),
                   lock_timeout: float = typer.Option(0, min=0, max=300), format: str = 'jsonl', max_wait: float = MAX_WAIT, no_throttle: bool = NO_THROTTLE, verbose: bool = False):
    """搜索博主，每行一个候选，末行 type=page 给出 next_cursor

    抖音结果混合博主卡片（source=user）和相关视频作者（source=video）；后者字段较少，可能和名称不完全相关
    示例：creator search --query 罗翔 --limit 10
    """
    creator_platform(platform)
    if not query.strip():
        raise typer.BadParameter('--query 不能为空')
    invoke('creator-search', **dict(locals()))


@creator.command('posts')
def creator_posts(reference: Optional[str] = typer.Option(None, '--creator', help='主页链接；抖音、B站还支持分享短链、sec_uid/UID 或完全匹配的名称，小红书需带 xsec_token'),
                  cursor: Optional[str] = typer.Option(None, help='上一次输出的 next_cursor；可不再提供 --creator'),
                  platform: str = 'dy', limit: int = typer.Option(20, min=1, max=100), profile: str = 'default',
                  data_dir: Optional[str] = None, non_interactive: bool = False,
                  qr: str = typer.Option('terminal', '--login-mode', '--qr', help='terminal / image / browser'),
                  login_timeout: int = typer.Option(300, min=1), timeout: int = typer.Option(900, min=1),
                  lock_timeout: float = typer.Option(0, min=0, max=300), format: str = 'jsonl', save: bool = False,
                  output_dir: Optional[str] = None, comments: bool = False, replies: bool = False,
                  quality: str = typer.Option('best', help='best、worst 或 720p 等'),
                  media: bool = typer.Option(True, '--media/--no-media', help='默认补齐媒体、字幕等能力；--no-media 只要列表字段，B站能省额度'),
                  include_source: bool = False, close: bool = CLOSE, headless: bool = HEADLESS, browse: str = BROWSE, max_wait: float = MAX_WAIT, no_throttle: bool = NO_THROTTLE, verbose: bool = False):
    """按主页顺序翻页采集博主作品，末行 type=page 给出 next_cursor 与博主资料

    单次最多 100 条，继续传 --cursor；has_more=false 表示已到末尾。翻页位置精确到页内，不漏条
    示例：creator posts --creator https://www.douyin.com/user/MS4w... --limit 50
    名称必须唯一且完全匹配，否则返回 CREATOR_AMBIGUOUS / CREATOR_NOT_FOUND 及 candidates
    """
    creator_platform(platform, 'posts')
    if not valid_quality(quality):
        raise typer.BadParameter('--quality 使用 best、worst 或如 720p')
    if not reference and not cursor:
        raise typer.BadParameter('需要 --creator 或 --cursor')
    options = dict(locals())
    options.pop('reference')
    invoke('collect', mode='creator', query=reference or '', **options)


@app.command('search')
def search_command(query: Optional[str] = typer.Option(None, help='关键词；只传 --cursor 时可省略'),
                   cursor: Optional[str] = typer.Option(None, help='上一次输出的 next_cursor'),
                   platform: str = 'dy', limit: int = typer.Option(20, min=1, max=100, help='本次最多返回多少条，默认一页 20 条'),
                   profile: str = 'default', data_dir: Optional[str] = None, non_interactive: bool = False,
                   qr: str = typer.Option('terminal', '--login-mode', '--qr', help='terminal / image / browser'),
                   login_timeout: int = typer.Option(300, min=1), timeout: int = typer.Option(900, min=1),
                   lock_timeout: float = typer.Option(0, min=0, max=300), format: str = 'jsonl', save: bool = False,
                   output_dir: Optional[str] = None, comments: bool = False, replies: bool = False,
                   quality: str = typer.Option('best', help='best、worst 或 720p 等'),
                   media: bool = typer.Option(True, '--media/--no-media', help='默认补齐媒体、字幕等能力；--no-media 只要列表字段，B站能省额度'),
                   include_source: bool = False,
                   cards: bool = typer.Option(False, '--cards', help='只要列表卡片（标题、作者、链接、封面、点赞），不逐条取详情；小红书和 B站一页省下十几次详情请求，要正文再用 collect --url'),
                   max_pages: Optional[int] = typer.Option(None, '--max-pages', min=1, max=10, help='这次最多翻几页，翻完停在下一页开头，next_cursor 从那里继续'),
                   browse: str = typer.Option('auto', '--browse', help='auto 和 api 直接取接口；human 像人一样在页面里搜：打字回车、慢慢往下滑，目前只有抖音，而且很容易弹验证'),
                   action_budget: Optional[int] = ACTION_BUDGET, stop_at: Optional[float] = STOP_AT, close: bool = CLOSE, headless: bool = HEADLESS, max_wait: float = MAX_WAIT, no_throttle: bool = NO_THROTTLE, verbose: bool = False):
    """按关键词分页采集作品，末行 type=page 给出 next_cursor

    --limit 是本次要多少条，--cursor 是从哪继续，两者独立；has_more=false 表示已到末尾
    示例：search --query 罗翔；search --cursor <next_cursor> --limit 50
    需要一次拿固定条数、不关心翻页时用 collect
    """
    creator_platform(platform, 'search')
    if not valid_quality(quality):
        raise typer.BadParameter('--quality 使用 best、worst 或如 720p')
    if not (query or '').strip() and not cursor:
        raise typer.BadParameter('需要 --query 或 --cursor')
    options = dict(locals())
    options['query'] = (query or '').strip()
    options['listCards'] = options['cardsOnly'] = options.pop('cards')
    if options['listCards']:
        options['media'] = False
    invoke('collect', mode='search', paged=True, **options)


def load_records(input, platform):
    """读取采集结果 JSON/JSONL，校验后返回记录和平台"""
    try:
        if input == '-':
            text = sys.stdin.read(20 * 1024 * 1024 + 1)
        else:
            with Path(input).open() as stream:
                text = stream.read(20 * 1024 * 1024 + 1)
        if len(text) > 20 * 1024 * 1024:
            raise ValueError('输入超过 20 MB')
        try:
            records = json.loads(text)
        except json.JSONDecodeError:
            records = [json.loads(line) for line in text.splitlines() if line.strip()]
        # 直接接 search/collect 的输出：--format json 是 {items, page}，JSONL 末行是分页信息
        if isinstance(records, dict) and isinstance(records.get('items'), list):
            records = records['items']
        records = records if isinstance(records, list) else [records]
        records = [r for r in records if not (isinstance(r, dict) and r.get('type') == 'page')]
        if not 1 <= len(records) <= 100 or any(not isinstance(r, dict) or not isinstance(r.get('id'), str) for r in records):
            raise ValueError('需要 1–100 条带 id/platform 的采集结果')
        platforms = {r.get('platform') for r in records}
        if len(platforms) != 1 or next(iter(platforms)) not in PLATFORMS:
            raise ValueError('输入必须属于同一受支持平台')
        detected = next(iter(platforms))
        if platform and platform != detected:
            raise ValueError('指定平台与输入不一致')
        platform = detected
        from media_downloader.selection import validate_record
        for record in records:
            validate_record(record)
    except (OSError, ValueError, TypeError) as error:
        raise typer.BadParameter(str(error)) from None
    return records, platform


@app.command('comments')
def comments_command(source: str = typer.Option(..., help='作品页面链接'), cursor: Optional[str] = typer.Option(None, help='上一页返回的 next_cursor'),
                     parent: Optional[str] = typer.Option(None, help='主评论 ID，传了就取这条评论的回复'),
                     platform: Optional[str] = None, profile: str = 'default', data_dir: Optional[str] = None,
                     non_interactive: bool = False, qr: str = typer.Option('terminal', '--login-mode', '--qr', help='terminal 终端二维码、image 图片、browser 浏览器'),
                     timeout: int = typer.Option(180, min=1), action_budget: Optional[int] = ACTION_BUDGET, stop_at: Optional[float] = STOP_AT, close: bool = CLOSE, headless: bool = HEADLESS, browse: str = BROWSE, max_wait: float = MAX_WAIT, no_throttle: bool = NO_THROTTLE, verbose: bool = False,
                     format: str = 'jsonl'):
    """取一页评论，支持 B 站、抖音、小红书

    comments --source '作品链接'

    comments --source '作品链接' --cursor '上一页的 next_cursor'

    comments --source '作品链接' --parent 主评论ID

    要批量就循环调用；collect --comments 仍可随采集带上有界评论
    """
    from desktop.links import allowed
    platform = platform or next((p for p in PLATFORMS if allowed(source, p)), None)
    if platform not in ('bili', 'dy', 'xhs') or not allowed(source, platform):
        raise typer.BadParameter('评论支持 B 站、抖音、小红书的 HTTPS 作品链接')
    invoke('comments', platform, profile, data_dir, query=source, mode='link', limit=1, cursor=cursor, parent=parent, paged=True,
           non_interactive=non_interactive, qr=qr, timeout=timeout, verbose=verbose, format=format, browse=browse, close=close, headless=headless, max_wait=max_wait, action_budget=action_budget, stop_at=stop_at, no_throttle=no_throttle)


@app.command('feed')
def feed_command(cursor: Optional[str] = typer.Option(None, help='上一页返回的 next_cursor'),
                 platform: str = 'dy', profile: str = 'default', data_dir: Optional[str] = None,
                 non_interactive: bool = False, qr: str = typer.Option('terminal', '--login-mode', '--qr', help='terminal 终端二维码、image 图片、browser 浏览器'),
                 timeout: int = typer.Option(180, min=1), action_budget: Optional[int] = ACTION_BUDGET, stop_at: Optional[float] = STOP_AT, close: bool = CLOSE, headless: bool = HEADLESS, browse: str = BROWSE, max_wait: float = MAX_WAIT, no_throttle: bool = NO_THROTTLE, verbose: bool = False,
                 format: str = 'jsonl'):
    """刷一页首页推荐，支持 B 站、抖音、小红书、知乎

    feed --platform dy

    feed --platform dy --cursor '上一页的 next_cursor'

    和桌面端推荐流同一套实现，只返回卡片字段（标题、作者、链接、封面、点赞），要正文和字幕再用 collect --url
    """
    from desktop.paging import FEED_PLATFORMS
    if platform not in FEED_PLATFORMS:
        raise typer.BadParameter('推荐支持：' + ', '.join(FEED_PLATFORMS))
    invoke('feed', platform, profile, data_dir, cursor=cursor, paged=True, non_interactive=non_interactive, qr=qr,
           timeout=timeout, verbose=verbose, format=format, browse=browse, close=close, headless=headless, max_wait=max_wait, action_budget=action_budget, stop_at=stop_at, no_throttle=no_throttle)


@app.command('transcribe')
def transcribe_command(file: Optional[str] = typer.Option(None, '--file', help='本地音视频文件'),
                       source: Optional[str] = typer.Option(None, help='作品页面链接，下载最低画质后转写'),
                       input: Optional[str] = typer.Option(None, '--input', help='采集结果 JSON/JSONL 文件，- 表示 stdin'),
                       check_only: bool = typer.Option(False, '--check', help='只检查 stt 服务是否可用'),
                       platform: Optional[str] = None, profile: str = 'default', data_dir: Optional[str] = None,
                       non_interactive: bool = False, qr: str = typer.Option('terminal', '--login-mode', '--qr', help='terminal 终端二维码、image 图片、browser 浏览器'),
                       timeout: int = typer.Option(1800, min=1), action_budget: Optional[int] = ACTION_BUDGET, stop_at: Optional[float] = STOP_AT, close: bool = CLOSE, headless: bool = HEADLESS, browse: str = BROWSE, max_wait: float = MAX_WAIT, no_throttle: bool = NO_THROTTLE, verbose: bool = False):
    """把视频转成带时间戳的文字，有平台字幕时直接用字幕

    需要 stt 语音转写服务（127.0.0.1:29556）：安装版自带，源码运行时用 vendor/stt 或本机的 stt 命令；模型不随包，--check 会列出缺什么

    transcribe --check

    transcribe --file ./video.mp4

    transcribe --source '作品链接'
    """
    import asyncio
    from desktop.links import allowed
    from desktop.transcribe import SttError, check, transcribe_file
    if check_only:
        state = asyncio.run(check())
        typer.echo(json.dumps(state, ensure_ascii=False))
        raise typer.Exit(0 if state['state'] in ('ready', 'installed') else 1)
    if sum(bool(v) for v in (file, source, input)) != 1:
        raise typer.BadParameter('--file、--source、--input 必须且只能选一个')
    if file:
        if not Path(file).is_file():
            raise typer.BadParameter('文件不存在')
        try:
            typer.echo(json.dumps(asyncio.run(transcribe_file(file)), ensure_ascii=False))
        except SttError as error:
            typer.echo(json.dumps({'code': error.code, 'message': str(error), 'retryable': error.code == 'stt_busy',
                                   **({'retry_after': error.retry_after} if error.retry_after else {})}, ensure_ascii=False), err=True)
            raise typer.Exit(5)
        return
    records = None
    if source:
        platform = platform or next((p for p in PLATFORMS if allowed(source, p)), None)
        if not platform or platform not in PLATFORMS or not allowed(source, platform):
            raise typer.BadParameter('无法识别作品平台，请检查 HTTPS 作品链接')
    else:
        records, platform = load_records(input, platform)
    # 下载管线要求一个输出目录，转写用自己的临时目录，这里用完即删
    with tempfile.TemporaryDirectory(prefix='mediacrawler-stt-run-') as folder:
        invoke('download', platform, profile, data_dir, query=source or '', mode='link', limit=1,
               records=records, kind='video', quality='worst', variant_id=None, transcribe=True,
               output_dir=folder, save=True, non_interactive=non_interactive, qr=qr,
               timeout=timeout, verbose=verbose, format='json', browse=browse, close=close, headless=headless, max_wait=max_wait, action_budget=action_budget, stop_at=stop_at, no_throttle=no_throttle)


@app.command('ocr')
def ocr_command(file: Optional[str] = typer.Option(None, '--file', help='本地图片'),
                source: Optional[str] = typer.Option(None, help='作品页面链接，下载全部图片后识别'),
                input: Optional[str] = typer.Option(None, '--input', help='采集结果 JSON/JSONL 文件，- 表示 stdin'),
                auto: bool = typer.Option(False, '--auto', help='配合 --input，只识别正文不到 100 字、至少两张图的图文帖'),
                check_only: bool = typer.Option(False, '--check', help='只检查当前环境能否识别图片'),
                platform: Optional[str] = None, profile: str = 'default', data_dir: Optional[str] = None,
                non_interactive: bool = False, qr: str = typer.Option('terminal', '--login-mode', '--qr', help='terminal 终端二维码、image 图片、browser 浏览器'),
                timeout: int = typer.Option(900, min=1), action_budget: Optional[int] = ACTION_BUDGET, stop_at: Optional[float] = STOP_AT, close: bool = CLOSE, headless: bool = HEADLESS, browse: str = BROWSE, max_wait: float = MAX_WAIT, no_throttle: bool = NO_THROTTLE, verbose: bool = False):
    """识别图文帖图片里的文字，干货写在图里、正文只有一句“见图”时用

    直接调用 rapidocr 库，模型每次运行只加载一次，打包版已内置；视频请用 transcribe

    ocr --check

    ocr --file ./note.jpg

    ocr --source '作品链接'

    ocr --input results.json --auto
    """
    import asyncio
    from desktop.links import allowed
    from desktop.ocr import OcrError, check, needs_ocr, ocr_file
    if check_only:
        state = check()
        typer.echo(json.dumps(state, ensure_ascii=False))
        raise typer.Exit(0 if state['state'] == 'ready' else 1)
    if sum(bool(v) for v in (file, source, input)) != 1:
        raise typer.BadParameter('--file、--source、--input 必须且只能选一个')
    if auto and not input:
        raise typer.BadParameter('--auto 只能配合 --input 使用')
    if file:
        if not Path(file).is_file():
            raise typer.BadParameter('文件不存在')
        try:
            typer.echo(json.dumps(asyncio.run(ocr_file(file)), ensure_ascii=False))
        except OcrError as error:
            typer.echo(json.dumps({'code': error.code, 'message': str(error), 'retryable': False}, ensure_ascii=False), err=True)
            raise typer.Exit(5)
        return
    if check()['state'] != 'ready':
        typer.echo(json.dumps({'code': 'ocr_unavailable', 'message': '当前环境没有 OCR 依赖，开发环境运行 uv sync 安装', 'retryable': False}, ensure_ascii=False), err=True)
        raise typer.Exit(5)
    records = None
    if source:
        platform = platform or next((p for p in PLATFORMS if allowed(source, p)), None)
        if not platform or platform not in PLATFORMS or not allowed(source, platform):
            raise typer.BadParameter('无法识别作品平台，请检查 HTTPS 作品链接')
    else:
        records, platform = load_records(input, platform)
        if auto:
            picked = [record for record in records if needs_ocr(record)]
            typer.echo(f'--auto：{len(records)} 条里有 {len(picked)} 条需要识别', err=True)
            if not picked:
                typer.echo('[]')
                return
            records = picked
    with tempfile.TemporaryDirectory(prefix='mediacrawler-ocr-run-') as folder:
        invoke('download', platform, profile, data_dir, query=source or '', mode='link', limit=1,
               records=records, kind='images', quality='best', variant_id=None, ocr=True,
               output_dir=folder, save=True, non_interactive=non_interactive, qr=qr,
               timeout=timeout, verbose=verbose, format='json', browse=browse, close=close, headless=headless, max_wait=max_wait, action_budget=action_budget, stop_at=stop_at, no_throttle=no_throttle)


@app.command('download')
def download_command(source: Optional[str] = typer.Option(None, help='作品页面链接，识别平台后获取媒体'),
                     input: Optional[str] = typer.Option(None, '--input', help='采集结果 JSON/JSONL 文件，- 表示 stdin；同平台最多 100 条'),
                     media_url: Optional[str] = typer.Option(None, help='具体 MP4/M3U8 直链，不启动浏览器'),
                     audio_url: Optional[str] = typer.Option(None, help='直链模式的独立音轨'),
                     referer: Optional[str] = typer.Option(None, help='直链模式需要的 Referer'),
                     platform: Optional[str] = None, profile: str = 'default', data_dir: Optional[str] = None,
                     kind: str = typer.Option('auto', help='auto/video/images；图集自动下载图片'),
                     quality: str = typer.Option('best', help='best/worst/720p 等；普通直链画质固定，HLS 可选择清单内档位'),
                     variant_id: Optional[str] = typer.Option(None, help='--input 中指定媒体版本 ID'),
                     output_dir: Optional[str] = typer.Option(None, help='下载目录，每次创建独立子目录；默认 Downloads/MediaCrawler'),
                     non_interactive: bool = False, qr: str = typer.Option('terminal', '--login-mode', '--qr', help='terminal 终端二维码 / image 图片二维码 / browser 临时浏览器扫码；始终静音'),
                     timeout: int = typer.Option(1800, min=1), close: bool = CLOSE, headless: bool = HEADLESS, browse: str = BROWSE, max_wait: float = MAX_WAIT, no_throttle: bool = NO_THROTTLE, verbose: bool = typer.Option(False, '--verbose', '-v')):
    """下载作品或已有媒体信息，共用桌面下载器，不自动安装 FFmpeg

    download --source '作品链接' --quality worst

    download --input results.json --variant-id video-2

    download --media-url 'https://cdn.example/video.mp4'

    分轨和点播 M3U8 需要系统 FFmpeg；不支持直播或加密 HLS
    已有媒体信息不会重新登录或刷新地址，过期后重新 collect/source 解析
    stdout 返回路径及错误 JSON；失败或部分成功退出非零
    """
    from desktop.links import allowed
    if sum(bool(v) for v in (source, input, media_url)) != 1:
        raise typer.BadParameter('--source、--input、--media-url 必须且只能选一个')
    if kind not in ('auto', 'video', 'images') or not valid_quality(quality):
        raise typer.BadParameter('kind 使用 auto/video/images；quality 使用 best/worst/720p 等')
    if (audio_url or referer) and not media_url:
        raise typer.BadParameter('--audio-url/--referer 仅用于 --media-url')
    if variant_id and not input:
        raise typer.BadParameter('--variant-id 需要 --input')
    records = None
    if source:
        platform = platform or next((p for p in PLATFORMS if allowed(source, p)), None)
        if not platform or platform not in PLATFORMS or not allowed(source, platform):
            raise typer.BadParameter('无法识别作品平台，请检查 HTTPS 作品链接')
    elif input:
        records, platform = load_records(input, platform)
    else:
        from urllib.parse import urlparse
        if any(urlparse(u).scheme != 'https' for u in (media_url, audio_url) if u):
            raise typer.BadParameter('媒体直链需要 HTTPS')
        if quality != 'best' and not urlparse(media_url).path.lower().endswith('.m3u8'):
            raise typer.BadParameter('普通媒体直链画质固定；只有明确的 .m3u8 清单可指定画质')
        platform = platform or 'direct'
        video = {'id': 'video-1', 'kind': 'video', 'url': media_url, 'height': None,
                 'hasAudio': not bool(audio_url), 'headers': {'Referer': referer} if referer else {}}
        candidates = [video]
        if audio_url:
            candidates.append({'id': 'audio-1', 'kind': 'audio', 'url': audio_url})
        records = [{'id': 'direct', 'platform': platform, 'contentType': 'video', 'images': [], 'media': {'variants': candidates}}]
        if kind == 'images':
            raise typer.BadParameter('--media-url 用于视频；图片请传采集结果')
    invoke('download', platform, profile, data_dir, query=source or '', mode='link', limit=1,
           records=records, kind=kind, quality=quality, variant_id=variant_id,
           output_dir=output_dir, save=True, non_interactive=non_interactive, qr=qr,
           timeout=timeout, verbose=verbose, format='json', browse=browse, close=close, headless=headless, max_wait=max_wait, no_throttle=no_throttle)


@auth.command('login')
def auth_login(platform: str = typer.Option(...), profile: str = 'default', data_dir: Optional[str] = None,
               qr: str = typer.Option('terminal', '--login-mode', '--qr', help='terminal 终端二维码 / image 图片二维码 / browser 临时浏览器扫码；始终静音'), login_timeout: int = typer.Option(300, min=1)):
    invoke('login', **locals())


@auth.command('status')
def auth_status(platform: str = typer.Option(...), profile: str = 'default', data_dir: Optional[str] = None):
    invoke('status', **locals(), non_interactive=True, timeout=90)


@auth.command('logout')
def auth_logout(platform: str = typer.Option(...), profile: str = 'default', data_dir: Optional[str] = None):
    invoke('logout', **locals(), timeout=120)


@session.command('recover')
def session_recover(platform: str = typer.Option(...), profile: str = 'default', data_dir: Optional[str] = None):
    if platform not in PLATFORMS or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', profile):
        raise typer.BadParameter('平台或 profile 无效')
    try:
        recover(data_dir, platform, profile)
        typer.echo(json.dumps({'recovered': True}))
    except (CLIError, RuntimeError) as error:
        busy = str(error) == 'PROFILE_BUSY'
        detail = {'code': str(error), 'message': profile_busy_message(platform, profile, data_dir) if busy else '仍有残留进程或锁无法清理，请检查后重试', 'retryable': busy}
        typer.echo(json.dumps(detail, ensure_ascii=False), err=True)
        # 退出码和其他命令一致：4 是 profile 占用，其余是 5
        raise typer.Exit(4 if busy else 5)


@session.command('status')
def session_status(data_dir: Optional[str] = None):
    """列出开着的浏览器：哪个平台、空闲多久、多久后自动关、停在哪"""
    from mediacrawler_cli.chrome import status
    root, _, _ = paths(data_dir, 'dy', 'default')
    typer.echo(json.dumps(status(root), ensure_ascii=False))


@session.command('open')
def session_open(platform: str = typer.Option(...), profile: str = 'default', data_dir: Optional[str] = None,
                 sound: bool = typer.Option(False, '--sound', help='放出声音；默认静音。和现在开着的不一样时会重开浏览器')):
    """打开这个平台的浏览器并一直留着，直到 session close；窗口放屏幕中间，给人用或调试"""
    from filelock import FileLock, Timeout
    from mediacrawler_cli import chrome
    if platform not in PLATFORMS or not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', profile):
        raise typer.BadParameter('平台或 profile 无效')
    if not chrome.enabled({}):
        raise typer.BadParameter('需要 macOS 和 Google Chrome')
    root, directory, base = paths(data_dir, platform, profile)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    base.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = chrome.session_path(root, platform, directory.name)
    try:
        with FileLock(str(base) + '.lock', timeout=0):
            chrome.ensure(root, platform, directory.name, directory, base, sound=sound)
            # 先标上再挪窗口：挪不动也不影响留着；fresh 去掉，后面的命令就不会把它收回角落
            state = chrome.update(path, hold=True, fresh=False)
            chrome.place(state, chrome.middle(state['window']))
    except Timeout:
        typer.echo(json.dumps({'code': 'PROFILE_BUSY', 'message': profile_busy_message(platform, profile, data_dir), 'retryable': True}, ensure_ascii=False), err=True)
        raise typer.Exit(4)
    typer.echo(json.dumps({'open': True, 'hold': True, 'sound': sound}))


@session.command('close')
def session_close(platform: str = typer.Option(...), profile: str = 'default', data_dir: Optional[str] = None):
    """立即关掉这个平台的浏览器；有命令正在用时返回 PROFILE_BUSY"""
    from filelock import FileLock, Timeout
    from mediacrawler_cli import chrome
    root, directory, base = paths(data_dir, platform, profile)
    path = chrome.session_path(root, platform, directory.name)
    state = chrome.read(path)
    if not state:
        typer.echo(json.dumps({'closed': False, 'reason': 'not_open'}))
        return
    try:
        with FileLock(str(base) + '.lock', timeout=0):
            chrome.close(state, path)
    except Timeout:
        typer.echo(json.dumps({'code': 'PROFILE_BUSY', 'message': profile_busy_message(platform, profile, data_dir), 'retryable': True}, ensure_ascii=False), err=True)
        raise typer.Exit(4)
    typer.echo(json.dumps({'closed': True}))


@app.command('clean')
def clean_command(platform: Optional[str] = None, profile: Optional[str] = None, data_dir: Optional[str] = None):
    """清理空闲工作缓存，保留登录态和导出结果"""
    from mediacrawler_cli.cleanup import clean
    try:
        typer.echo(json.dumps(clean(data_dir, platform, profile)))
    except ValueError as error:
        raise typer.BadParameter(str(error)) from None


@app.command()
def check(platform: Optional[str] = typer.Option(None, help='检查单个平台'),
          all: bool = typer.Option(False, help='检查全部平台，网络只测一次'),
          network: bool = typer.Option(True, help='DNS、HTTP 与本机网络诊断'),
          speed: bool = typer.Option(True, help='有界参考测速；--no-speed 只检查连通性'),
          qr_timeout: int = typer.Option(POLICY['qr_timeout_ms'] // 1000, min=1, max=120, help='取码总预算（秒），不含浏览器启动与网络诊断'),
          defaults: bool = typer.Option(False, help='输出共用超时、失败阈值和错误枚举，不访问网络')):
    """网络 → 平台页面 → 实际提取二维码，输出 JSONL 诊断报告

    check --platform bili / check --all / check --defaults

    每个对象有 type、status、policy；失败含 error.code/stage/retryable
    网络报告附 DNS/HTTP、参考下载均值/中位数和节点样本，不代表宽带套餐速度
    测速失败仍继续检查平台；代理路径不同会单独标识，不因 DNS 失败跳过浏览器
    临时独立 profile、无头静音、不扫码、不修改现有登录态
    退出码：0 平台检查通过，5 至少一项平台检查失败（包括进程超时）
    """
    from desktop.health import POLICY, ERRORS, URLS
    if defaults:
        typer.echo(json.dumps({'policy': POLICY, 'error_codes': ERRORS}))
        return
    if bool(platform) == all:
        raise typer.BadParameter('请选择 --platform 或 --all')
    if platform and platform not in PLATFORMS:
        raise typer.BadParameter('平台：' + ', '.join(PLATFORMS))
    targets = list(PLATFORMS) if all else [platform]
    failed = False
    with tempfile.TemporaryDirectory(prefix='mediacrawler-check-') as directory:
        if network:
            try:
                invoke('network-check', targets[0], data_dir=directory, timeout=40,
                       probe_urls=[URLS[p] for p in targets], speed=speed)
            except typer.Exit as error:
                # Ctrl+C 要停下整个检查，不当成这一项失败继续往下
                if error.exit_code == 130:
                    raise
                typer.echo(json.dumps({'type': 'network', 'status': 'failed',
                                      'error': {'code': 'UNKNOWN', 'stage': 'network'}, 'policy': POLICY}))
        for selected in targets:
            try:
                invoke('check', selected, data_dir=directory, timeout=qr_timeout + 45,
                       qr_timeout_ms=qr_timeout * 1000)
            except typer.Exit as error:
                if error.exit_code == 130:
                    raise
                failed = True
    if failed:
        raise typer.Exit(5)


@app.command()
def doctor():
    """检查本机 Chromium、Node、Python 与平台模块；网络和二维码请用 check"""
    from playwright.sync_api import sync_playwright
    from mediacrawler_cli.browser import options
    import shutil
    with sync_playwright() as playwright:
        browser = Path(options(playwright).get('executable_path', playwright.chromium.executable_path))
        try:
            instance = playwright.chromium.launch(headless=True, args=['--mute-audio'], timeout=15000, **options(playwright))
            instance.close()
            launch = True
        except Exception:
            launch = False
    result = {'chromium': browser.exists() and launch, 'node': bool(shutil.which('node')), 'python': sys.version.split()[0], 'browser': str(browser)}
    import contextlib
    import os
    previous = Path.cwd()
    try:
        os.chdir(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
        with contextlib.redirect_stdout(sys.stderr):
            import execjs
            from desktop.native_platforms import create_native
            from desktop.result_store import ResultStore
            execjs.eval('1 + 1')
            for platform in PLATFORMS:
                create_native(platform, ResultStore(platform, 1, lambda *a, **kw: None))
        result['platform_modules'] = True
    except Exception as error:
        result['platform_modules'] = False
        result['dependency_error'] = type(error).__name__
    finally:
        os.chdir(previous)
    typer.echo(json.dumps(result))
    if not all((result['chromium'], result['node'], result['platform_modules'])):
        raise typer.Exit(1)


@app.command('install-browser')
def install_browser():
    from playwright.__main__ import main as playwright_main
    sys.argv = ['playwright', 'install', 'chromium']
    playwright_main()


def main():
    import os
    root = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
    if getattr(sys, 'frozen', False):
        from platformdirs import user_cache_path
        os.environ.setdefault('PLAYWRIGHT_BROWSERS_PATH', str(user_cache_path('ms-playwright', appauthor=False)))
        os.environ['PATH'] = str(root / 'bin') + os.pathsep + os.environ.get('PATH', '')
    # 桌面端和 CLI 共用这一份运行时，桌面用 -u -m <worker> 启动内部 worker
    if sys.argv[1:3] == ['-u', '-m']:
        from desktop.python_entry import main as desktop_worker
        desktop_worker()
        return
    if len(sys.argv) == 3 and sys.argv[1] == '_worker':
        from mediacrawler_cli.worker import main as worker
        worker(sys.argv[2])
    elif len(sys.argv) == 3 and sys.argv[1] == '_keep':
        from mediacrawler_cli.chrome import keep
        keep(sys.argv[2])
    else:
        app()


if __name__ == '__main__':
    main()
