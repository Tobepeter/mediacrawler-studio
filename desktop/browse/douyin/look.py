"""看多久：按内容多少估停留秒数。都是初值，没有线上压测，有了实测再调"""
import random

READ = 14  # 扫读，每秒多少字


def about(seconds, low, high):
    return min(max(seconds * random.uniform(0.7, 1.3), low), high)


def work(detail):
    """看一条作品：图文按张数和字数；视频多数看一小段，有的划走，有的多看一会儿，不超过片长"""
    images = detail.get('images') or []
    if images:
        return about(len(images) * 2.2 + len(detail.get('desc') or '') / READ, 3, 40)
    roll = random.random()
    if roll < 0.2:
        planned = random.uniform(3, 6)
    elif roll < 0.8:
        planned = random.uniform(8, 22)
    else:
        planned = random.uniform(22, 45)
    length = ((detail.get('video') or {}).get('duration') or 0) / 1000
    return min(planned, max(3, length)) if length else planned


def comments(rows):
    words = sum(len(row.get('text') or '') for row in rows)
    return about(words / READ + len(rows) * 0.2, 2, 40)


def cards(count):
    """扫一屏封面和标题"""
    return about(count * 0.35, 2, 15)
