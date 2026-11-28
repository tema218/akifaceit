"""Рендер карточки «Профиль игрока» через Pillow — тёмно-синий «стеклянный» стиль с голубым акцентом.

render_profile(data, avatar_bytes, banner_bytes) -> bytes (JPEG)
  avatar_bytes — аватарка (своя или из Telegram), banner_bytes — свой баннер шапки (Premium), оба необязательны

Раскладка нарисована в «дизайн-единицах» W x H и умножается на S для чёткости,
потом картинка уменьшается до OUT_WIDTH.

Необязательные ресурсы:
  assets/profile_bg.jpg        — фон (и баннер шапки); без него рисуется процедурный фон
  assets/maps/<карта>.png      — иконки карт (rust.png, sandstone.png, province.png, zone9.png, sakura.png)
  fonts/Inter-*.ttf            — шрифт Inter, иначе берётся системный
"""
import io
import math
import os
import threading
from types import SimpleNamespace

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from elo import level_bounds
from themes import DEFAULT_THEME, THEMES

BASE = os.path.dirname(os.path.abspath(__file__))
BG_PATH = os.path.join(BASE, "assets", "profile_bg.jpg")
MAPS_DIR = os.path.join(BASE, "assets", "maps")

W, H = 1025, 955   # дизайн-единицы
S = 3              # масштаб рендера (суперсэмплинг для чёткости)
OUT_WIDTH = 2048   # финальная ширина

MAPS = ["Rust", "Sandstone", "Province", "Zone 9", "Sakura"]
MAP_COLORS = {
    "Rust": (214, 96, 72), "Sandstone": (232, 176, 72), "Province": (116, 196, 150),
    "Zone 9": (126, 158, 232), "Sakura": (232, 132, 180),
}

# ---- цвета: тема подставляется на время рендера (см. themes.py), RED/GREEN — общие для всех тем.
# Плашка PREMIUM и роль OWNER не имеют своих цветов: они считаются от акцента текущей темы.
T = SimpleNamespace(**THEMES[DEFAULT_THEME])
_render_lock = threading.Lock()   # тема — общее состояние модуля, поэтому рендеры идут по очереди
RED = (255, 96, 96)
GREEN = (96, 222, 150)
WHITE = (255, 255, 255)
BLACK = (0, 0, 0)


def _mix(a, b, k):
    return tuple(round(x + (y - x) * k) for x, y in zip(a, b))


def _lum(c) -> float:
    """Грубая яркость цвета 0..1 (нужна, чтобы выбрать тёмный или светлый текст на плашке)."""
    r, g, b = (v / 255 for v in c[:3])
    return 0.2126 * r + 0.7152 * g + 0.0722 * b

_REG = [
    "fonts/Inter-Regular.ttf", "fonts/Inter.ttf",
    "C:/Windows/Fonts/segoeui.ttf", "C:/Windows/Fonts/arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "DejaVuSans.ttf",
]
_BOLD = [
    "fonts/Inter-SemiBold.ttf", "fonts/Inter-Bold.ttf",
    "C:/Windows/Fonts/segoeuib.ttf", "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "DejaVuSans-Bold.ttf",
]
_font_cache: dict = {}


def font(size: float, bold: bool = False) -> ImageFont.FreeTypeFont:
    key = (round(size * S), bold)
    if key in _font_cache:
        return _font_cache[key]
    for path in (_BOLD if bold else _REG):
        full = path if os.path.isabs(path) or ":" in path else os.path.join(BASE, path)
        try:
            f = ImageFont.truetype(full, key[0])
            _font_cache[key] = f
            return f
        except OSError:
            continue
    f = ImageFont.load_default()
    _font_cache[key] = f
    return f


class Canvas:
    """Холст в режиме RGB: полупрозрачные заливки смешиваются с фоном."""

    def __init__(self, img: Image.Image):
        self.img = img
        self.d = ImageDraw.Draw(img, "RGBA")

    def rrect(self, box, r, fill=None, outline=None, width=1):
        x0, y0, x1, y1 = box
        self.d.rounded_rectangle((x0 * S, y0 * S, x1 * S, y1 * S), radius=r * S,
                                 fill=fill, outline=outline, width=max(1, round(width * S)))

    def text(self, xy, s, size, fill=None, bold=False, anchor="la"):
        self.d.text((xy[0] * S, xy[1] * S), s, font=font(size, bold), fill=fill or T.ink, anchor=anchor)

    def tw(self, s, size, bold=False) -> float:
        return font(size, bold).getlength(s) / S

    def line(self, p0, p1, fill, width=1):
        self.d.line((p0[0] * S, p0[1] * S, p1[0] * S, p1[1] * S), fill=fill, width=max(1, round(width * S)))

    def circle(self, cx, cy, r, fill=None, outline=None, width=1):
        self.d.ellipse(((cx - r) * S, (cy - r) * S, (cx + r) * S, (cy + r) * S),
                       fill=fill, outline=outline, width=max(1, round(width * S)))

    def ring(self, cx, cy, r, w, frac, color=None, track=None):
        """Кольцо-прогресс с закруглёнными концами, старт сверху."""
        color, track = color or T.accent, track or T.track
        box = ((cx - r) * S, (cy - r) * S, (cx + r) * S, (cy + r) * S)
        self.d.ellipse(box, outline=track, width=round(w * S))
        frac = max(0.0, min(1.0, frac))
        if frac <= 0:
            return
        self.d.arc(box, -90, -90 + 360 * frac, fill=color, width=round(w * S))
        for a in (-90, -90 + 360 * frac):
            x = cx + (r - w / 2) * math.cos(math.radians(a))
            y = cy + (r - w / 2) * math.sin(math.radians(a))
            self.circle(x, y, w / 2, fill=color)

    def bar(self, x0, x1, y, h, frac, color=None, track=None):
        color, track = color or T.accent, track or T.track
        self.rrect((x0, y, x1, y + h), h / 2, fill=track)
        frac = max(0.0, min(1.0, frac))
        if frac > 0:
            self.rrect((x0, y, x0 + max(h, (x1 - x0) * frac), y + h), h / 2, fill=color)

    def star(self, cx, cy, r, fill):
        pts = []
        for i in range(10):
            rad = r if i % 2 == 0 else r * 0.42
            a = math.radians(-90 + i * 36)
            pts.append(((cx + rad * math.cos(a)) * S, (cy + rad * math.sin(a)) * S))
        self.d.polygon(pts, fill=fill)

    def card(self, box, r=26):
        self.rrect(box, r, fill=T.card, outline=T.card_border)

    def title(self, x, y, s, size=17):
        """Заголовок с двойной чертой «|| Statistic»."""
        self.rrect((x, y - 7, x + 2.4, y + 7), 1, fill=T.accent)
        self.rrect((x + 5, y - 7, x + 7.4, y + 7), 1, fill=T.accent)
        self.text((x + 14, y), s, size, T.accent, True, "lm")


# ---------------------------------------------------------------- фон

def _cover(im: Image.Image, w: int, h: int) -> Image.Image:
    k = max(w / im.width, h / im.height)
    im = im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS)
    x, y = (im.width - w) // 2, (im.height - h) // 2
    return im.crop((x, y, x + w, y + h))


def _background() -> Image.Image:
    w, h = W * S, H * S
    if T.use_photo and os.path.exists(BG_PATH):
        try:
            im = _cover(Image.open(BG_PATH).convert("RGB"), w, h)
            return Image.blend(im, Image.new("RGB", (w, h), (4, 9, 17)), 0.45)
        except Exception:
            pass
    # процедурный фон: тёмно-синий с бирюзовыми размытыми свечениями
    sw, sh = w // 4, h // 4
    g1, g2, g3, g4 = T.bg_glows
    im = Image.new("RGB", (sw, sh), T.bg_base)
    d = ImageDraw.Draw(im)
    k = sw / W
    d.ellipse((-150 * k, -120 * k, 450 * k, 300 * k), fill=g1)
    d.ellipse((330 * k, 380 * k, 1100 * k, 800 * k), fill=g2)
    d.polygon([(250 * k, 520 * k), (760 * k, 330 * k), (840 * k, 470 * k), (330 * k, 700 * k)], fill=g3)
    d.ellipse((560 * k, 700 * k, 1100 * k, 1050 * k), fill=g4)
    im = im.filter(ImageFilter.GaussianBlur(38 * k))
    return im.resize((w, h), Image.BICUBIC)


def _round_mask(size, r) -> Image.Image:
    m = Image.new("L", size, 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size[0] - 1, size[1] - 1), radius=r, fill=255)
    return m


def _custom_banner(raw: bytes, size) -> Image.Image | None:
    """Свой баннер игрока (Premium): картинка по размеру шапки + затемнение слева, чтобы читался текст."""
    try:
        im = _cover(Image.open(io.BytesIO(raw)).convert("RGB"), *size)
    except Exception:
        return None
    grad = Image.linear_gradient("L").rotate(90).resize(size)          # слева 0 → справа 255
    shade = grad.point(lambda v: int(140 - v * 90 / 255))              # слева ~55%, справа ~20%
    return Image.composite(Image.new("RGB", size, (6, 10, 16)), im, shade)


def _banner(cv: Canvas, box, r=26, custom: bytes | None = None) -> bool:
    """Баннер шапки: свой (если передан) или кусок фона, справа затемнённый.
    Возвращает True, если нарисован свой баннер."""
    x0, y0, x1, y1 = (round(v * S) for v in box)
    size = (x1 - x0, y1 - y0)
    crop = _custom_banner(custom, size) if custom else None
    own = crop is not None
    if crop is None:
        crop = cv.img.crop((x0, y0, x1, y1))
        if T.banner_boost:
            crop = crop.point(lambda v: min(255, int(v * 1.5 + 6)))
        grad = Image.linear_gradient("L").rotate(90).resize(size)          # слева 0 → справа 255
        grad = grad.point(lambda v: int(max(0, v - 70) * 255 / 185))
        crop = Image.composite(Image.new("RGB", size, T.banner_end), crop, grad)
    cv.img.paste(crop, (x0, y0), _round_mask(size, r * S))
    cv.rrect(box, r, outline=T.card_border)
    return own


def _avatar(cv: Canvas, avatar: bytes | None, nickname: str, x, y, size, r=14):
    px = round(size * S)
    im = None
    if avatar:
        try:
            im = Image.open(io.BytesIO(avatar)).convert("RGB")
            m = min(im.size)
            im = im.crop(((im.width - m) // 2, (im.height - m) // 2,
                          (im.width + m) // 2, (im.height + m) // 2)).resize((px, px), Image.LANCZOS)
        except Exception:
            im = None
    if im is None:
        im = Image.new("RGB", (px, px), T.avatar_bg)
        ImageDraw.Draw(im).text((px / 2, px / 2), (nickname[:1] or "?").upper(),
                                font=font(size * 0.5, True), fill=T.ink, anchor="mm")
    cv.img.paste(im, (round(x * S), round(y * S)), _round_mask((px, px), r * S))
    cv.rrect((x, y, x + size, y + size), r, outline=T.avatar_out + (255,), width=1)


ROLE_COLORS = {"ADMIN": RED}   # ADMIN всегда красный; OWNER и остальные роли — акцент текущей темы
BADGE_GAP = 8


def _role_color(role: str):
    return ROLE_COLORS.get(role, T.accent)


def _crown(cv: Canvas, cx, cy, w, color):
    """Маленькая корона для плашки OWNER (шрифты эмодзи-корону не рисуют, поэтому полигон)."""
    h = w * 0.8
    pts = [(0, 1), (0, .28), (.25, .58), (.5, 0), (.75, .58), (1, .28), (1, 1)]
    cv.d.polygon([((cx - w / 2 + px * w) * S, (cy - h / 2 + py * h) * S) for px, py in pts], fill=color)


def _status_icon(cv: Canvas, kind: str, cx, cy, c):
    """Иконки статусов (шрифты эмодзи не рисуют): ban — перечёркнутый круг, mute — лицо без рта, warn — «!»."""
    c = tuple(c[:3]) + (255,)
    r = 5.2
    if kind == "ban":
        cv.circle(cx, cy, r, outline=c, width=1.5)
        cv.line((cx - r * .7, cy + r * .7), (cx + r * .7, cy - r * .7), c, 1.5)
    elif kind == "mute":
        cv.circle(cx, cy, r, outline=c, width=1.3)
        cv.circle(cx - 1.9, cy - 1.3, .9, fill=c)
        cv.circle(cx + 1.9, cy - 1.3, .9, fill=c)
        cv.line((cx - 2.1, cy + 2.2), (cx + 2.1, cy + 2.2), c, 1.3)
    else:   # warn
        cv.rrect((cx - 1.1, cy - 5.4, cx + 1.1, cy + 1.6), 1, fill=c)
        cv.circle(cx, cy + 3.9, 1.25, fill=c)


def _role_badge(cv: Canvas, x, y, label, color, h=18, crown=False, backed=False, icon=None) -> float:
    """Плашка роли (OWNER, ADMIN, PLAYER ...) или статуса. Возвращает ширину.
    crown — корона слева (OWNER); icon — "ban" | "mute" | "warn" (статус наказания);
    backed — тёмная подложка, когда плашка лежит на пользовательском баннере."""
    c = tuple(color[:3])
    if backed and _lum(c) < 0.5:   # тёмный акцент (светлые темы) на тёмной подложке не читается — осветляем
        c = _mix(c, WHITE, .6)
    if icon and T.light and not backed:   # жёлтый/оранжевый на светлой карточке не читается — темним
        c = _mix(c, BLACK, .32)
    cw = 14 if (crown or icon) else 0
    w = cv.tw(label, 10, True) + 22 + cw
    if backed:
        cv.rrect((x, y, x + w, y + h), h / 2, fill=(8, 10, 16, 160))
    cv.rrect((x, y, x + w, y + h), h / 2, fill=c + ((72 if crown else 40 if icon else 28),),
             outline=c + (210 if crown else 200,))
    if crown:
        _crown(cv, x + 16, y + h / 2, 10, c)
        cv.text((x + 11 + cw, y + h / 2), label, 10, c, True, "lm")
    elif icon:
        _status_icon(cv, icon, x + 15, y + h / 2, c)
        cv.text((x + 11 + cw, y + h / 2), label, 10, c, True, "lm")
    else:
        cv.text((x + w / 2, y + h / 2), label, 10, c, True, "mm")
    return w


def _premium_palette(accent):
    """Цвета плашки PREMIUM из акцента темы: (светлый, средний, тёмный, текст, обводка).
    У светлых акцентов текст тёмный, у тёмных (светлая тема, «Молочная») — белый."""
    if _lum(accent) >= 0.5:
        return (_mix(accent, WHITE, .60), accent, _mix(accent, BLACK, .35),
                _mix(accent, BLACK, .88), _mix(accent, WHITE, .80))
    return (_mix(accent, WHITE, .18), accent, _mix(accent, BLACK, .40), WHITE, _mix(accent, WHITE, .55))


def _premium_badge(cv: Canvas, x, y, h=18, label="PREMIUM") -> float:
    """Плашка PREMIUM в цвете темы: градиент, блик, мягкое свечение и звезда. Возвращает ширину."""
    w = h + 1 + cv.tw(label, 10, True) + 13
    pad = 12
    c_light, c_mid, c_dark, c_text, c_out = _premium_palette(T.accent)
    # свечение
    glow = Image.new("RGBA", (round((w + 2 * pad) * S), round((h + 2 * pad) * S)), (0, 0, 0, 0))
    ImageDraw.Draw(glow).rounded_rectangle(
        (pad * S, pad * S, (pad + w) * S, (pad + h) * S), radius=h / 2 * S, fill=tuple(c_mid) + (130,))
    glow = glow.filter(ImageFilter.GaussianBlur(6 * S))
    cv.img.paste(glow, (round((x - pad) * S), round((y - pad) * S)), glow)
    # градиент темы слева направо + блик на верхней половине
    pw, ph = round(w * S), round(h * S)
    stops = [(0.0, c_dark), (0.28, c_light), (0.62, c_mid), (1.0, c_dark)]
    fill = Image.new("RGB", (pw, ph))
    fd = ImageDraw.Draw(fill)
    for i in range(pw):
        t = i / max(1, pw - 1)
        for (t0, c0), (t1, c1) in zip(stops, stops[1:]):
            if t0 <= t <= t1:
                k = (t - t0) / (t1 - t0)
                fd.line((i, 0, i, ph), fill=tuple(round(a + (b - a) * k) for a, b in zip(c0, c1)))
                break
    shine = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    ImageDraw.Draw(shine).rectangle((0, 0, pw, ph // 2), fill=(255, 255, 255, 55))
    fill.paste(shine, (0, 0), shine)
    cv.img.paste(fill, (round(x * S), round(y * S)), _round_mask((pw, ph), h / 2 * S))
    cv.rrect((x, y, x + w, y + h), h / 2, outline=tuple(c_out) + (255,), width=1)
    cv.star(x + h / 2 + 1, y + h / 2 + 0.5, 5.6, c_text)
    cv.text((x + h + 1, y + h / 2), label, 10, c_text, True, "lm")
    return w


# ---------------------------------------------------------------- метрики

def _metrics(data: dict) -> dict:
    kills, deaths = data["kills"], data["deaths"]
    rounds = data.get("rounds", 0)
    games = data.get("matches_total", 0)
    assists = data.get("assists", 0)
    if rounds:
        kpr, dpr, apr = kills / rounds, deaths / rounds, assists / rounds
        svr = max(0.0, min(1.0, 1 - deaths / rounds))
        impact = max(0.0, 2.13 * kpr + 0.42 * apr - 0.41)
        rating = max(0.0, 0.0073 * svr * 100 + 0.3591 * kpr - 0.5329 * dpr + 0.2372 * impact + 0.1587)
    else:
        kpr = svr = impact = rating = 0.0
    return {
        "kd": kills / deaths if deaths else float(kills),
        "rating": rating, "avg": kills / games if games else 0.0, "impact": impact,
        "kpr": kpr, "assists": assists, "svr": svr,
    }


def _league(level: int) -> str:
    if level <= 3:
        return "Bronze"
    if level <= 6:
        return "Silver"
    if level <= 9:
        return "Gold"
    return "Elite"


# ---------------------------------------------------------------- рендер

def render_profile(data: dict, avatar: bytes | None = None, banner: bytes | None = None) -> bytes:
    """См. _render. Тема берётся из data["theme"] (ключ из themes.THEMES).
    avatar — картинка аватарки (своя или из Telegram), banner — свой баннер шапки (только Premium)."""
    with _render_lock:
        T.__dict__.update(THEMES.get(data.get("theme"), THEMES[DEFAULT_THEME]))
        return _render(data, avatar, banner)


def _render(data: dict, avatar: bytes | None = None, banner: bytes | None = None) -> bytes:
    """data: nickname, game_id, created_at, elo, level, played, balance,
    wins, kills, deaths, rank (int|None), top (list[(nick, elo)]), season (int),
    а также: rounds, matches_total, recent (list[bool], новые первыми), maps ({карта: (W, L)}),
    role ('OWNER'|'ADMIN'|'PLAYER'), device (str), assists (int), premium (bool)."""
    cv = Canvas(_background())
    m = _metrics(data)
    nick = data["nickname"]

    # ============ шапка
    own_banner = _banner(cv, (33, 30, 992, 166), custom=banner)
    # на своём баннере (может быть любой картинкой) текст всегда светлый, независимо от темы
    head_ink = WHITE if own_banner else T.ink
    id_color = (206, 214, 228) if own_banner else (96, 130, 164)
    _avatar(cv, avatar, nick, 60, 54, 86)
    x = 170
    if data["rank"]:
        label = f"#{data['rank']}"
        bw = cv.tw(label, 11, True) + 18
        cv.rrect((x, 52, x + bw, 70), 6, fill=T.chip_fill, outline=T.chip_out + (255,))
        cv.text((x + bw / 2, 61), label, 11, T.accent, True, "mm")
    premium = bool(data.get("premium"))
    ny, idy, ry = 91, 120, 134
    nsize = 32
    while nsize > 20 and font(nsize, True).getlength(nick) > 520 * S:
        nsize -= 2
    cv.text((x, ny), nick, nsize, head_ink, True, "lm")
    id_line = f"ID: {data['game_id']}" + (f"   [{data['clan_tag']}]" if data.get("clan_tag") else "")
    cv.text((x, idy), id_line, 12.5, id_color, False, "lm")
    # ряд плашек под ником: роль, затем PREMIUM и любые следующие (data["badges"] = [(текст, цвет[, иконка]), ...])
    role = data.get("role", "PLAYER")
    bx = x
    bx += _role_badge(cv, bx, ry, role, _role_color(role), crown=(role == "OWNER"), backed=own_banner) + BADGE_GAP
    if premium:
        bx += _premium_badge(cv, bx, ry) + BADGE_GAP
    for badge in data.get("badges", []):   # (текст, цвет) или (текст, цвет, иконка) — бан / мут / предупреждения
        label, color = badge[0], badge[1]
        bx += _role_badge(cv, bx, ry, label, color, backed=own_banner,
                          icon=badge[2] if len(badge) > 2 else None) + BADGE_GAP
    # Достижения, выбранные в настройках: маленькие значки без подписей.
    for glyph in data.get("achievement_badges", [])[:3]:
        cv.circle(bx + 9, ry + 9, 9, fill=T.badge_fill, outline=T.accent + (235,))
        cv.text((bx + 9, ry + 9), str(glyph), 11, T.accent, True, "mm")
        bx += 23

    # ============ Statistic
    cv.card((33, 188, 727, 504), 26)
    cv.title(53, 214, "Statistic")
    cv.text((708, 214), f"Season {data['season']}", 10.5, T.gray, False, "rm")

    # K/D кольцо
    cv.rrect((53, 234, 171, 336), 20, fill=T.tile, outline=T.tile_border)
    kills, deaths = data["kills"], data["deaths"]
    share = kills / (kills + deaths) if kills + deaths else 0
    cv.ring(112, 285, 38, 5, share)
    cv.text((112, 281), f"{m['kd']:.2f}", 21, T.ink, True, "mm")
    cv.text((112, 301), "K/D", 9.5, T.gray, False, "mm")

    # K / D / Level
    cv.rrect((192, 234, 708, 332), 18, fill=T.tile, outline=T.tile_border)
    cv.text((212, 258), f"K = {kills}", 13, T.ink, True, "lm")
    cv.text((212 + cv.tw(f"K = {kills}", 13, True) + 22, 258), f"D = {deaths}", 13, T.ink, True, "lm")
    lo, hi = level_bounds(data["level"])
    cv.text((212, 282), "Level", 13, T.ink, True, "lm")
    cv.text((212 + cv.tw("Level  ", 13, True), 282), f"{data['level']}  ·  {data['elo']} ELO", 13, T.accent, False, "lm")
    frac = (data["elo"] - lo) / (hi - lo + 1) if hi else 1.0
    cv.bar(212, 688, 298, 6, frac)
    cv.text((212, 318), str(lo), 9, T.gray, False, "lm")
    cv.text((688, 318), f"{hi}" if hi else f"{lo}+", 9, T.gray, False, "rm")

    # 6 плиток
    tiles = [
        [("RATING", f"{m['rating']:.2f}", m["rating"] / 2), ("AVG", f"{m['avg']:.1f}", m["avg"] / 30),
         ("IMPACT", f"{m['impact']:.2f}", m["impact"] / 10)],
        [("KPR", f"{m['kpr']:.2f}", m["kpr"] / 3), ("ASSISTS", str(m["assists"]), m["assists"] / 10),
         ("SVR", f"{m['svr']:.2f}", m["svr"])],
    ]
    cols = [(53, 264), (275, 486), (497, 708)]
    rows = [(350, 412), (424, 486)]
    for ri, (y0, y1) in enumerate(rows):
        for ci, (x0, x1) in enumerate(cols):
            lab, val, frac = tiles[ri][ci]
            cv.rrect((x0, y0, x1, y1), 16, fill=T.tile, outline=T.tile_border)
            cv.text((x0 + 14, y0 + 15), lab, 9, T.gray, False, "lm")
            cv.text((x0 + 14, y0 + 33), val, 16, T.ink, True, "lm")
            cv.bar(x0 + 14, x1 - 14, y0 + 47, 4, frac)

    # ============ Device
    cv.card((749, 188, 992, 282), 24)
    cv.text((769, 223), "Device", 17, T.accent, True, "lm")
    cv.text((769, 253), data.get("device") or "MOBILE", 15, T.ink, True, "lm")

    # ============ League
    cv.card((749, 304, 992, 588), 24)
    cv.text((769, 330), "LEAGUE", 11, T.gray, False, "lm")
    cv.text((769, 362), _league(data["level"]), 24, T.ink, True, "lm")
    cv.rrect((937, 322, 973, 358), 10, fill=T.badge_fill, outline=T.accent + (255,))
    cv.star(955, 340, 8.5, T.accent)
    top = data["top"][:6]
    if top:
        for i, item in enumerate(top):
            n, e = item[0], item[1]
            top_avatar = item[2] if len(item) > 2 else None
            y0 = 392 + i * 31
            me = n == nick
            cv.rrect((767, y0, 974, y0 + 26), 8, fill=T.row_fill,
                     outline=T.accent + (255,) if me else T.tile_border)
            cv.text((777, y0 + 13), f"#{i + 1}", 11, T.ink, True, "lm")
            if top_avatar:
                _avatar(cv, top_avatar, n, 803, y0 + 4, 18, r=9)
            else:
                cv.circle(812, y0 + 13, 9, fill=T.row_circle, outline=T.row_circle_out)
                cv.text((812, y0 + 13), (n[:1] or "?").upper(), 9, T.ink, True, "mm")
            nm = n if len(n) <= 11 else n[:10] + "…"
            cv.text((828, y0 + 13), nm, 11.5, T.ink, True, "lm")
            cv.text((962, y0 + 13), str(e), 11.5, T.gray, False, "rm")
    else:
        cv.text((870, 470), "No ranked players yet", 11.5, T.gray, False, "mm")

    # ============ Recent Matches
    cv.card((749, 610, 992, 905), 24)
    cv.text((769, 636), "Recent Matches", 16, T.accent, True, "lm")
    recent = data.get("recent", [])[:20]
    tw_, th_, gx, gy = 35, 42, 8, 12
    for i in range(20):
        r, c = divmod(i, 5)
        x0 = 768 + c * (tw_ + gx)
        y0 = 662 + r * (th_ + gy)
        if i < len(recent):
            won = recent[i]
            fill = (T.win_fill if won else T.loss_fill) + (255,)
            out = (T.win_out if won else T.loss_out) + (255,)
            cv.rrect((x0, y0, x0 + tw_, y0 + th_), 9, fill=fill, outline=out)
            cv.text((x0 + tw_ / 2, y0 + th_ / 2), "W" if won else "L", 13, T.win_text if won else T.loss_text, True, "mm")
        else:
            cv.rrect((x0, y0, x0 + tw_, y0 + th_), 9, fill=T.empty, outline=T.tile_border)

    # ============ Map Statistic
    cv.card((33, 526, 727, 905), 26)
    cv.title(53, 552, "Map Statistic")
    maps = data.get("maps", {})
    tw_all = sum(w for w, _ in maps.values())
    tl_all = sum(l for _, l in maps.values())
    wr_all = tw_all / (tw_all + tl_all) if tw_all + tl_all else 0
    cv.rrect((53, 586, 171, 704), 20, fill=T.tile, outline=T.tile_border)
    cv.ring(112, 645, 40, 5, wr_all)
    cv.text((112, 641), f"{round(wr_all * 100)}%", 20, T.ink, True, "mm")
    cv.text((112, 661), f"W={tw_all} L={tl_all}", 9, T.gray, False, "mm")
    for i, name in enumerate(MAPS):
        w_, l_ = maps.get(name, (0, 0))
        wr = round(w_ / (w_ + l_) * 100) if w_ + l_ else 0
        y0 = 586 + i * 61
        cv.rrect((192, y0, 708, y0 + 54), 14, fill=T.tile, outline=T.tile_border)
        ix, iy, isz = 210, y0 + 8, 38
        map_image_files = {
            "Rust": "rust.jpg",
            "Sandstone": "sandstone.jpg",
            "Province": "province.webp",
            "Zone 9": "zone9.jpg",
            "Sakura": "sakura.jpg",
        }
        icon = os.path.join(MAPS_DIR, map_image_files[name])
        if os.path.exists(icon):
            try:
                im = Image.open(icon).convert("RGBA").resize((isz * S, isz * S), Image.LANCZOS)
                cv.img.paste(im, (ix * S, iy * S), im)
            except Exception:
                icon = None
        else:
            icon = None
        if not icon:
            col = MAP_COLORS[name]
            cv.rrect((ix, iy, ix + isz, iy + isz), 10, fill=col + (60,), outline=col + (230,), width=1.2)
            marker = "Z9" if name == "Zone 9" else name[0]
            cv.text((ix + isz / 2, iy + isz / 2), marker, 15, col, True, "mm")
        cv.text((260, y0 + 16), name, 13, T.ink, True, "lm")
        cv.text((260, y0 + 33), f"W = {w_}   L = {l_}   |   W/R = {wr}%", 10, T.gray, False, "lm")
        cv.bar(260, 690, y0 + 44, 3, wr / 100, color=T.accent)

    cv.text((992, 930), "SEASON %d" % data["season"], 9.5, T.dim, True, "rm")

    out = cv.img.resize((OUT_WIDTH, round(OUT_WIDTH * H / W)), Image.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, "JPEG", quality=97, subsampling=0, optimize=True)  # 4:4:4 — тонкий текст не мылится
    return buf.getvalue()


if __name__ == "__main__":
    demo = dict(
        nickname="akkima", game_id="10010661", created_at="2026-10-26 10:00:00",
        elo=1240, level=6, played=26, balance=496,
        wins=21, kills=496, deaths=280, rank=1,
        top=[("akkima", 2222), ("cayamu", 3004 - 900), ("pora", 2025 - 900), ("shama", 1100),
             ("deko", 1064), ("pidor", 1000)],
        season=1, rounds=26 * 20, matches_total=26, role="OWNER",
        recent=[True, True, False, True, True, False, True, True, True, False, True, True],
        maps={"Rust": (6, 2), "Sandstone": (9, 1), "Province": (6, 2), "Zone 9": (4, 2), "Sakura": (5, 3)},
    )
    # python profile_card.py [тема ...] — демо-карточки (по умолчанию все темы)
    import sys
    for key in (sys.argv[1:] or THEMES):
        with open(f"demo_profile_{key}.jpg", "wb") as f:
            f.write(render_profile({**demo, "theme": key, "premium": True}))