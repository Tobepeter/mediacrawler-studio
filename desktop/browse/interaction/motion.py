"""鼠标轨迹，移植自 Cua Cursor Motion 的 adaptive 风格

原库：github.com/trycua/cua，libs/typescript/cursor-motion，MIT License，全文见同目录 cua-cursor-motion.LICENSE
用时按 Fitts 定律（越远、目标越小越慢），速度慢起慢停，路线微弯；只用于正常的移动和点击，不用于滑块"""
import bisect
import math

FRAME_MS = 1000 / 120


def min_jerk(t):
    return t ** 3 * (10 - 15 * t + 6 * t * t)


def in_out_cubic(t):
    return 4 * t ** 3 if t < 0.5 else 1 - (2 - 2 * t) ** 3 / 2


def in_out_sine(t):
    return 0.5 - 0.5 * math.cos(math.pi * t)


class Curve:
    """按弧长取点的曲线，快慢只由速度决定，不受曲线参数疏密影响"""

    def __init__(self, point, segments=256):
        self.point, self.segments, self.lengths = point, segments, [0.0]
        previous = point(0)
        for index in range(1, segments + 1):
            current = point(index / segments)
            self.lengths.append(self.lengths[-1] + math.dist(current, previous))
            previous = current

    def at(self, fraction):
        fraction = min(max(fraction, 0), 1)
        if self.lengths[-1] < 1e-9:
            return self.point(fraction)
        target = fraction * self.lengths[-1]
        index = min(max(bisect.bisect_left(self.lengths, target), 1), self.segments)
        span = self.lengths[index] - self.lengths[index - 1] or 1
        return self.point((index - 1 + (target - self.lengths[index - 1]) / span) / self.segments)


def bow(start, end, amount):
    """往一侧微弯的二次曲线"""
    dx, dy = end[0] - start[0], end[1] - start[1]
    middle = ((start[0] + end[0]) / 2 - dy * amount, (start[1] + end[1]) / 2 + dx * amount)
    return Curve(lambda u: tuple((1 - u) ** 2 * start[i] + 2 * (1 - u) * u * middle[i] + u * u * end[i] for i in (0, 1)))


def arc(start, end, size, handle=0.3, flow=0.2):
    """长距离的大弧线"""
    dx, dy = end[0] - start[0], end[1] - start[1]
    lean = (flow + 1) / 2
    first, second = size * (1 - 0.5 * lean), size * (1 - 0.5 * (1 - lean))
    a = (start[0] + dx * handle - dy * first, start[1] + dy * handle + dx * first)
    b = (end[0] - dx * handle - dy * second, end[1] - dy * handle + dx * second)
    return Curve(lambda u: tuple((1 - u) ** 3 * start[i] + 3 * (1 - u) ** 2 * u * a[i] + 3 * (1 - u) * u * u * b[i] + u ** 3 * end[i] for i in (0, 1)))


def fitts(distance, width):
    return min(max(50 + 150 * math.log2(distance / width + 1), 180), 1400)


def careful_speed(s):
    if s < 0.4:
        return 0.04 + math.sin(math.pi * s / 0.8)
    if s < 0.85:
        return 1 - 0.65 * in_out_sine((s - 0.4) / 0.45)
    return 0.02 + 0.35 * math.sqrt(max((1 - s) / 0.15, 0))


def careful_ease(steps=600):
    """小目标：后段放慢，对准了再停"""
    times = [0.0]
    for index in range(1, steps + 1):
        times.append(times[-1] + 1 / max(careful_speed((index - 0.5) / steps), 1e-3))

    def ease(fraction):
        moment = fraction * times[-1]
        index = min(max(bisect.bisect_left(times, moment), 1), steps)
        return (index - 1 + (moment - times[index - 1]) / max(times[index] - times[index - 1], 1e-9)) / steps
    return ease


def plan(start, end, width=24, side=None, bend=1, size=0.3):
    """一次移动的 [(毫秒, x, y)]；side、bend、size 不给时和原库一致"""
    distance, width = math.dist(start, end), max(width, 4)
    side = side or (-1 if end[0] >= start[0] else 1)
    if width < 16:
        curve, duration, ease = bow(start, end, 0.03 * bend * side), fitts(distance, width) * 1.2, careful_ease()
    elif distance > 900:
        curve, duration, ease = arc(start, end, size * side), min(max(350 + 0.35 * distance, 450), 1100), in_out_cubic
    else:
        curve, duration, ease = bow(start, end, 0.02 * bend * side), fitts(distance, width), min_jerk
    count = max(math.ceil(duration / FRAME_MS), 2)
    points = [(index / count * duration, *curve.at(ease(index / count))) for index in range(count + 1)]
    points[0], points[-1] = (0, *start), (duration, *end)
    return points
