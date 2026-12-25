#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""体脂秤推送趋势图：用 Pillow 画一张双 Y 轴折线图（体重 + BMI）。

样式对齐旧版 matplotlib 图：蓝色实线圆点为体重（左轴），
橙色虚线方块为 BMI（右轴），标题与坐标轴均为中文。
HA 容器自带 Pillow，不依赖 matplotlib；2 倍超采样后缩小，线条与文字更平滑。
中文字体放在 /config/fonts/ 下（msyh.ttc / msyhbd.ttc / simhei.ttf），找不到时退回 DejaVu。
"""
from __future__ import annotations

import glob
import io
import logging
import math
from datetime import datetime, timedelta

from PIL import Image, ImageDraw, ImageFont

_LOGGER = logging.getLogger(__name__)

S = 2  # 超采样倍数
W, H = 1080, 440  # 约 2.45:1，匹配微信图文卡片封面区域比例，避免上下被裁
BG = "#ffffff"
INK = "#1f1f1f"
SUB = "#666666"
GRID = "#e6e6e6"
BORDER = "#333333"
BLUE = "#2b6fd6"
ORANGE = "#d9772b"

_FONT_CACHE: dict[tuple[int, bool], ImageFont.FreeTypeFont] = {}


def _font(size: int, bold: bool = False):
    """优先使用 /config/fonts 下的中文字体，其次 DejaVu，最后内置字体。"""
    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    names = (
        ["msyhbd.ttc", "msyhbd.ttf", "msyh.ttc", "simhei.ttf"]
        if bold
        else ["msyh.ttc", "msyh.ttf", "simhei.ttf"]
    )
    patterns = []
    for n in names:
        patterns.append(f"/config/fonts/{n}")
        patterns.append(f"/config/fonts/**/{n}")
    for n in names:
        patterns.append(f"/usr/share/fonts/**/{n}")
    patterns += [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold
        else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/local/lib/python*/site-packages/**/DejaVuSans*.ttf",
    ]
    for pat in patterns:
        hits = glob.glob(pat, recursive=True)
        if hits:
            try:
                f = ImageFont.truetype(hits[0], size * S)
                _FONT_CACHE[key] = f
                return f
            except Exception:  # noqa: BLE001
                continue
    try:
        f = ImageFont.load_default(size=size * S)
    except Exception:  # noqa: BLE001
        f = ImageFont.load_default()
    _FONT_CACHE[key] = f
    return f


def _points(history: dict, key: str):
    """[(ts_str, value)] -> [(datetime, float)]，按时间升序。"""
    out = []
    for item in (history or {}).get(key) or []:
        try:
            ts, val = item[0], float(item[1])
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            out.append((dt, val))
        except Exception:  # noqa: BLE001
            continue
    out.sort(key=lambda x: x[0])
    return out


def _nice_ticks(lo: float, hi: float, n: int = 5):
    """取整到 1/2/2.5/5×10^k 的刻度，返回 (lo, hi, step)。"""
    if hi <= lo:
        hi = lo + 1.0
    raw = (hi - lo) / max(n - 1, 1)
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    step = 10 * mag
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            step = m * mag
            break
    nlo = math.floor(lo / step) * step
    nhi = math.ceil(hi / step) * step
    if nhi <= nlo:
        nhi = nlo + step
    return nlo, nhi, step


def _frange(lo: float, hi: float, step: float):
    vals = []
    v = lo
    while v <= hi + step * 1e-6:
        vals.append(round(v, 6))
        v += step
    return vals


def _dashed_polyline(d: ImageDraw.ImageDraw, pts, fill, width: int,
                     dash: float = 9.0, gap: float = 6.0) -> None:
    """沿折线绘制虚线。pts 为像素坐标列表。"""
    if len(pts) < 2:
        return
    on = True
    remain = dash * S
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        dx, dy = x2 - x1, y2 - y1
        seg = math.hypot(dx, dy)
        if seg <= 0:
            continue
        pos = 0.0
        while pos < seg:
            step = min(remain, seg - pos)
            t0, t1 = pos / seg, (pos + step) / seg
            if on:
                d.line(
                    [(x1 + dx * t0, y1 + dy * t0), (x1 + dx * t1, y1 + dy * t1)],
                    fill=fill, width=width,
                )
            pos += step
            remain -= step
            if remain <= 1e-6:
                on = not on
                remain = (dash if on else gap) * S


def _vtext(img: Image.Image, text: str, font, fill, cx: float, cy: float,
           angle: int) -> None:
    """绘制旋转文字，中心对齐到 (cx, cy)。"""
    bbox = font.getbbox(text)
    tw = max(bbox[2] - bbox[0], 1) + 8
    th = max(bbox[3] - bbox[1], 1) + 8
    tmp = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    td = ImageDraw.Draw(tmp)
    td.text((4 - bbox[0], 4 - bbox[1]), text, font=font, fill=fill)
    rot = tmp.rotate(angle, expand=True, resample=Image.BICUBIC)
    img.paste(rot, (int(cx - rot.width / 2), int(cy - rot.height / 2)), rot)


def render_trend_png(person: str, history: dict) -> bytes | None:
    """渲染近 30 天体重 + BMI 双轴趋势图，返回 PNG 字节；无数据返回 None。"""
    w_all = _points(history, "weight")
    b_all = _points(history, "bmi")
    if not w_all and not b_all:
        return None

    # 图中只画最近 30 天；统计区同时给出近 30 天 / 近 365 天最高最低
    last_dt = max(dt for dt, _ in w_all + b_all)
    cutoff30 = last_dt - timedelta(days=30)
    wpts = [(dt, v) for dt, v in w_all if dt >= cutoff30]
    bpts = [(dt, v) for dt, v in b_all if dt >= cutoff30]

    img = Image.new("RGB", (W * S, H * S), BG)
    d = ImageDraw.Draw(img)

    left, right = 78, W - 96
    top, bottom = 46, H - 130
    pw, ph = right - left, bottom - top

    # 标题
    name = str(person or "")
    d.text((W * S / 2, 20 * S), f"{name} | 体重与BMI（近30天）",
           font=_font(17, bold=True), fill=INK, anchor="mm")

    # 时间范围（左右留白，避免首尾点贴边）
    all_dt = [dt for dt, _ in wpts] + [dt for dt, _ in bpts]
    t0, t1 = min(all_dt), max(all_dt)
    span = (t1 - t0).total_seconds()
    if span <= 0:
        t0, t1 = t0 - timedelta(hours=12), t1 + timedelta(hours=12)
        span = (t1 - t0).total_seconds()
    xlo, xhi = t0 - timedelta(seconds=span * 0.06), t1 + timedelta(seconds=span * 0.16)
    xspan = (xhi - xlo).total_seconds()

    def x_of(dt):
        return (left + (dt - xlo).total_seconds() / xspan * pw) * S

    # 两个 Y 轴各自取范围
    def axis_range(pts, min_pad):
        vals = [v for _, v in pts]
        if not vals:
            return None
        lo, hi = min(vals), max(vals)
        pad = max((hi - lo) * 0.18, min_pad)
        return _nice_ticks(lo - pad, hi + pad, 5)

    wr = axis_range(wpts, 0.3)
    br = axis_range(bpts, 0.2)

    # 网格（用左轴或右轴的刻度位置，统一以左轴为主）
    ref = wr or br
    ref_lo, ref_hi, ref_step = ref
    yticks_ref = _frange(ref_lo, ref_hi, ref_step)
    for v in yticks_ref:
        y = (bottom - (v - ref_lo) / (ref_hi - ref_lo) * ph) * S
        d.line([(left * S, y), (right * S, y)], fill=GRID, width=S)

    # X 轴刻度与竖向网格（跨度不足两天时改用时刻，避免日期重复）
    short = span < 2 * 86400
    fmt = "%H:%M" if short else "%m-%d"
    n_x = 5 if span > 0 else 1
    seen_labels = set()
    for i in range(n_x):
        frac = i / (n_x - 1) if n_x > 1 else 0.5
        dt = t0 + timedelta(seconds=span * frac)
        x = x_of(dt)
        d.line([(x, top * S), (x, bottom * S)], fill=GRID, width=S)
        lab = dt.strftime(fmt)
        if lab in seen_labels:
            continue
        seen_labels.add(lab)
        d.text((x, (bottom + 9) * S), lab,
               font=_font(11), fill="#333333", anchor="ma")

    # 绘图边框
    d.rectangle([left * S, top * S, right * S, bottom * S], outline=BORDER, width=S)

    # ---- 体重（左轴，蓝色实线 + 圆点）----
    if wr and wpts:
        lo, hi, step = wr
        def y_w(v):
            return (bottom - (v - lo) / (hi - lo) * ph) * S
        for v in _frange(lo, hi, step):
            y = y_w(v)
            d.text(((left - 10) * S, y), f"{v:.2f}", font=_font(11),
                   fill=BLUE, anchor="rm")
        xy = [(x_of(dt), y_w(v)) for dt, v in wpts]
        if len(xy) >= 2:
            d.line(xy, fill=BLUE, width=int(2.2 * S), joint="curve")
        r = 4.2 * S
        for x, y in xy:
            d.ellipse([x - r, y - r, x + r, y + r], fill=BG,
                      outline=BLUE, width=int(2.2 * S))
        # 最新值标签
        lx, ly = xy[-1]
        lab = f"{wpts[-1][1]:.2f} kg"
        d.text((lx + 10 * S, ly - 14 * S), lab, font=_font(13, bold=True),
               fill=BLUE, anchor="la")

    # ---- BMI（右轴，橙色虚线 + 方块）----
    if br and bpts:
        lo, hi, step = br
        def y_b(v):
            return (bottom - (v - lo) / (hi - lo) * ph) * S
        for v in _frange(lo, hi, step):
            y = y_b(v)
            d.text(((right + 8) * S, y), f"{v:.2f}", font=_font(11),
                   fill=ORANGE, anchor="lm")
        xy = [(x_of(dt), y_b(v)) for dt, v in bpts]
        _dashed_polyline(d, xy, ORANGE, int(2.2 * S), dash=9.0, gap=6.0)
        hs = 4.0 * S
        for x, y in xy:
            d.rectangle([x - hs, y - hs, x + hs, y + hs], fill=BG,
                        outline=ORANGE, width=int(2.2 * S))

    # 轴标题
    _vtext(img, "体重 (kg)", _font(12), BLUE, 22 * S, ((top + bottom) / 2) * S, 90)
    _vtext(img, "BMI", _font(12), ORANGE, (W - 16) * S,
           ((top + bottom) / 2) * S, -90)
    # 横轴已是日期/时刻，不再额外占一行“日期”标题

    # 统计区：近 30 天 / 近 365 天 最高、最低
    def _stat_line(label, pts_all, unit, color):
        if not pts_all:
            return
        cut365 = last_dt - timedelta(days=365)
        v30 = [v for dt, v in pts_all if dt >= cutoff30]
        v365 = [v for dt, v in pts_all if dt >= cut365]

        def _fmt(vals):
            if not vals:
                return "—"
            return f"最高 {max(vals):.2f} / 最低 {min(vals):.2f}"

        text = (f"{label}　近30天 {_fmt(v30)} {unit}　｜　"
                f"近365天 {_fmt(v365)} {unit}")
        d.text((W * S / 2, stat_y[0] * S), text, font=_font(11), fill=color,
               anchor="mm")
        stat_y[0] += 22

    stat_y = [bottom + 58]
    _stat_line("体重", w_all, "kg", BLUE)
    _stat_line("BMI", b_all, "", ORANGE)

    out = io.BytesIO()
    img.resize((W, H), Image.LANCZOS).save(out, format="PNG", optimize=True)
    return out.getvalue()
