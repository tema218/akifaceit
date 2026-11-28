"""Темы карточки профиля.

Тема описывается несколькими базовыми цветами, остальные (рамки, плитки, дорожки, W/L-плитки)
считаются из них функцией _build. Любую тему можно подправить, добавив ключ "override".

Добавить новую тему: допиши запись в _RAW, она сразу появится в настройках.
"""

DEFAULT_THEME = "arctic"   # тема по умолчанию и для игроков без Premium


def _mix(a, b, k):
    return tuple(round(x + (y - x) * k) for x, y in zip(a, b))


# коэффициенты «подмешивания» цвета: у тёмных тем — акцент, у светлых — цвет текста
_F_DARK = dict(card_border=.16, tile=.05, tile_b=.12, track=.22, row=.06, circle=.25,
               circle_out=.45, badge=.30, avatar=.30, chip=.28)
_F_LIGHT = dict(card_border=.13, tile=.035, tile_b=.09, track=.10, row=.02, circle=.08,
                circle_out=.20, badge=.14, avatar=.14, chip=.16)

_RAW = {
    "arctic": dict(
        title="Арктическая", title_en="Arctic", mode="dark", surface=(8, 16, 29), accent=(86, 196, 255), ink=(240, 246, 255),
        bg=((5, 10, 19), [(10, 36, 66), (14, 82, 96), (16, 52, 72), (8, 40, 70)]),
        override=dict(
            card=(8, 16, 29, 214), card_border=(27, 46, 70), tile=(11, 22, 38, 230),
            tile_border=(24, 41, 62), track=(24, 50, 74), gray=(138, 158, 180), dim=(92, 112, 134),
            row_fill=(14, 28, 46, 235), row_circle=(24, 62, 92), row_circle_out=(50, 100, 140),
            badge_fill=(20, 64, 96, 200), chip_fill=(16, 60, 92, 230), chip_out=(30, 90, 130),
            win_fill=(36, 96, 128), win_out=(60, 140, 180), empty=(11, 22, 38, 200),
            avatar_bg=(20, 52, 78), avatar_out=(60, 90, 120),
            use_photo=True,
        ),
    ),
    "violet": dict(
        title="Фиолетовая", title_en="Violet", mode="dark", surface=(26, 14, 42), accent=(184, 132, 255), ink=(244, 236, 255),
        bg=((16, 8, 28), [(52, 22, 88), (72, 30, 110), (56, 24, 92), (38, 16, 66)]),
    ),
    "dune": dict(
        title="Дюна", title_en="Dune", mode="dark", surface=(28, 26, 20), accent=(255, 184, 64), ink=(250, 244, 230),
        bg=((18, 16, 10), [(54, 42, 18), (70, 52, 20), (44, 40, 24), (36, 30, 14)]),
    ),
    "forest": dict(
        title="Лесная", title_en="Forest", mode="dark", surface=(18, 28, 18), accent=(140, 214, 76), ink=(238, 248, 232),
        bg=((8, 16, 9), [(20, 50, 22), (34, 70, 24), (24, 48, 28), (14, 36, 18)]),
    ),
    "graphite": dict(
        title="Графитовая", title_en="Graphite", mode="dark", surface=(26, 26, 30), accent=(226, 228, 236), ink=(244, 244, 247),
        bg=((14, 14, 16), [(34, 34, 38), (46, 46, 52), (30, 30, 34), (24, 24, 28)]),
    ),
    "pink": dict(
        title="Розовая", title_en="Pink", mode="dark", surface=(34, 20, 28), accent=(255, 158, 200), ink=(252, 240, 246),
        bg=((20, 10, 16), [(58, 22, 42), (76, 30, 56), (46, 20, 38), (36, 14, 28)]),
    ),
    "ember": dict(
        title="Янтарная", title_en="Ember", mode="dark", surface=(30, 20, 15), accent=(255, 186, 108), ink=(252, 242, 232),
        bg=((18, 11, 8), [(60, 30, 14), (80, 44, 18), (50, 30, 18), (38, 22, 12)]),
    ),
    "jade": dict(
        title="Нефритовая", title_en="Jade", mode="dark", surface=(14, 32, 27), accent=(104, 228, 168), ink=(232, 250, 242),
        bg=((6, 18, 15), [(10, 50, 40), (14, 82, 66), (14, 56, 46), (8, 38, 32)]),
    ),
    "clear": dict(
        title="Ясная", title_en="Clear", mode="dark", surface=(20, 22, 40), accent=(140, 152, 238), ink=(238, 240, 252),
        bg=((10, 12, 22), [(26, 30, 66), (36, 44, 92), (28, 32, 70), (20, 24, 54)]),
    ),
    "black": dict(
        title="Тёмная", title_en="Dark", mode="dark", surface=(12, 12, 14), accent=(240, 240, 244), ink=(246, 246, 248),
        bg=((3, 3, 4), [(14, 14, 16), (20, 20, 24), (12, 12, 14), (10, 10, 12)]),
    ),
    "light": dict(
        title="Светлая", title_en="Light", mode="light", surface=(232, 234, 239), accent=(70, 88, 122), ink=(28, 32, 40),
        bg=((206, 210, 218), [(198, 203, 213), (216, 220, 227), (201, 206, 215), (210, 214, 222)]),
    ),
    "milk": dict(
        title="Молочная", title_en="Milk", mode="light", surface=(241, 229, 209), accent=(160, 106, 62), ink=(62, 48, 36),
        bg=((222, 207, 184), [(214, 197, 172), (232, 219, 198), (217, 201, 177), (226, 212, 190)]),
        override=dict(
            card=(241, 229, 209, 238), card_border=(214, 196, 168), tile=(232, 218, 194, 240),
            tile_border=(210, 192, 164), track=(214, 197, 170), row_fill=(236, 223, 201, 240),
            empty=(232, 218, 194, 200), banner_end=(200, 182, 154),
            win_fill=(234, 212, 174), win_out=(190, 150, 100), win_text=(104, 66, 28),
            loss_fill=(230, 206, 198), loss_out=(198, 142, 130), loss_text=(140, 52, 44),
        ),
    ),
}


def _build(raw: dict) -> dict:
    dark = raw["mode"] == "dark"
    S, A, ink = raw["surface"], raw["accent"], raw["ink"]
    tint = A if dark else ink
    f = _F_DARK if dark else _F_LIGHT
    base, glows = raw["bg"]
    t = dict(
        title=raw["title"], title_en=raw["title_en"], light=not dark, accent=A, ink=ink,
        gray=_mix(ink, S, .42 if dark else .40), dim=_mix(ink, S, .62 if dark else .58),
        card=(*S, 214 if dark else 228),
        card_border=_mix(S, tint, f["card_border"]),
        tile=(*_mix(S, tint, f["tile"]), 230),
        tile_border=_mix(S, tint, f["tile_b"]),
        track=_mix(S, tint, f["track"]),
        row_fill=(*_mix(S, tint, f["row"]), 235),
        row_circle=_mix(S, tint, f["circle"]),
        row_circle_out=_mix(S, tint, f["circle_out"]),
        badge_fill=(*_mix(S, A, f["badge"]), 200),
        chip_fill=(*_mix(S, A, f["chip"]), 230),
        chip_out=_mix(S, A, .40 if dark else .35),
        empty=(*_mix(S, tint, f["tile"]), 200),
        avatar_bg=_mix(S, A, f["avatar"]),
        avatar_out=_mix(S, A, .45 if dark else .35),
        bg_base=base, bg_glows=glows,
        banner_boost=dark,
        banner_end=(0, 0, 0) if dark else _mix(base, ink, .12),
        use_photo=False,
    )
    if dark:
        t.update(win_fill=_mix(S, A, .35), win_out=_mix(S, A, .60), win_text=ink,
                 loss_fill=(90, 36, 52), loss_out=(140, 60, 80), loss_text=(255, 150, 160))
    else:
        t.update(win_fill=(214, 238, 224), win_out=(130, 196, 160), win_text=(24, 88, 56),
                 loss_fill=(248, 218, 222), loss_out=(216, 140, 152), loss_text=(150, 36, 56))
    t.update(raw.get("override", {}))
    return t


THEMES: dict[str, dict] = {key: _build(raw) for key, raw in _RAW.items()}


def theme_title(key: str, lang: str = "ru") -> str:
    """Название темы на языке интерфейса ("ru" или "en")."""
    t = THEMES[key]
    return t["title_en"] if lang == "en" else t["title"]