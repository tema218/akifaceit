"""Свои картинки профиля: аватарка (для всех) и баннер шапки (только Premium).

Игрок присылает фото (или картинку файлом) — оно сжимается в JPEG и хранится в players.db
(таблица profile_images). Так ничего не лежит на диске отдельными файлами и не зависит от file_id Telegram.

  avatar — сразу обрезается по центру до квадрата 512x512 (рисуется в карточке в рамке 86x86);
  banner — хранится целиком (до 2400 px по большей стороне) вместе с положением и масштабом:
           pos_x / pos_y (0..1 — где стоит рамка обрезки внутри картинки) и zoom (1 = вписано по краю,
           больше — приближение). Под шапку профиля (пропорции 959x136) картинка обрезается при показе
           функцией crop_banner(), поэтому игрок может двигать её стрелками в настройках.
"""
import io
import time

import aiosqlite
from PIL import Image, ImageOps

from shop import DB_PATH

AVATAR_SIZE = (512, 512)
BANNER_SIZE = (2100, 298)            # пропорции шапки профиля 959 x 136
BANNER_SOURCE_MAX = 2400             # большая сторона сохраняемого исходника баннера
MAX_FILE_BYTES = 15 * 1024 * 1024    # больше не качаем
MAX_PIXELS = 50_000_000              # защита от «бомб» (огромных по разрешению картинок)
KINDS = ("avatar", "banner")


# ---------------------------------------------------------------- обработка картинки

def _open_rgb(raw: bytes) -> Image.Image:
    im = Image.open(io.BytesIO(raw))
    if im.width * im.height > MAX_PIXELS:
        raise ValueError("слишком большое разрешение")
    im = ImageOps.exif_transpose(im)                       # учитываем поворот с телефона
    if im.mode in ("RGBA", "LA", "P") and ("A" in im.getbands() or "transparency" in im.info):
        rgba = im.convert("RGBA")                           # прозрачность — на тёмную подложку
        bg = Image.new("RGB", rgba.size, (16, 20, 28))
        bg.paste(rgba, mask=rgba.getchannel("A"))
        return bg
    return im.convert("RGB")


def _jpeg(im: Image.Image) -> bytes:
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=92, optimize=True)
    return buf.getvalue()


def process_avatar(raw: bytes) -> bytes:
    """Любая картинка -> квадратная JPEG-аватарка (обрезка по центру). Бросает исключение, если не картинка."""
    return _jpeg(ImageOps.fit(_open_rgb(raw), AVATAR_SIZE, Image.LANCZOS, centering=(0.5, 0.5)))


def process_banner(raw: bytes) -> bytes:
    """Любая картинка -> JPEG-исходник баннера (целиком, без обрезки; большая картинка уменьшается)."""
    im = _open_rgb(raw)
    im.thumbnail((BANNER_SOURCE_MAX, BANNER_SOURCE_MAX), Image.LANCZOS)
    return _jpeg(im)


# ---------------------------------------------------------------- положение баннера

def _view(w: int, h: int, px: float, py: float, zoom: float):
    """Рамка обрезки (left, top, width, height) в пикселях исходника.
    zoom=1 — рамка максимальная для пропорций шапки; px/py — доля свободного места слева/сверху."""
    aspect = BANNER_SIZE[0] / BANNER_SIZE[1]
    if w / h > aspect:
        cw, ch = h * aspect, float(h)
    else:
        cw, ch = float(w), w / aspect
    cw, ch = cw / zoom, ch / zoom
    px, py = min(1.0, max(0.0, px)), min(1.0, max(0.0, py))
    return (w - cw) * px, (h - ch) * py, cw, ch


def _size(raw: bytes) -> tuple[int, int]:
    return Image.open(io.BytesIO(raw)).size       # читает только заголовок


def crop_banner(raw: bytes, px: float = 0.5, py: float = 0.5, zoom: float = 1.0) -> bytes:
    """Исходник баннера + положение -> JPEG точно под шапку профиля."""
    im = Image.open(io.BytesIO(raw)).convert("RGB")
    left, top, cw, ch = _view(im.width, im.height, px, py, max(1.0, zoom))
    box = (round(left), round(top), min(im.width, round(left + cw)), min(im.height, round(top + ch)))
    return _jpeg(im.crop(box).resize(BANNER_SIZE, Image.LANCZOS))


def banner_slack(raw: bytes, zoom: float = 1.0) -> tuple[float, float]:
    """Сколько пикселей исходника «свободно» по ширине и высоте при данном масштабе
    (0 — по этой оси картинку двигать некуда)."""
    w, h = _size(raw)
    _, _, cw, ch = _view(w, h, 0, 0, max(1.0, zoom))
    return w - cw, h - ch


def rezoom(raw: bytes, px: float, py: float, old_zoom: float, new_zoom: float) -> tuple[float, float]:
    """Новые px/py, при которых центр кадра остаётся на месте при смене масштаба."""
    w, h = _size(raw)
    left, top, cw, ch = _view(w, h, px, py, max(1.0, old_zoom))
    cx, cy = left + cw / 2, top + ch / 2
    _, _, ncw, nch = _view(w, h, 0, 0, max(1.0, new_zoom))

    def frac(center, size, full):
        slack = full - size
        return 0.5 if slack < 1e-6 else min(1.0, max(0.0, (center - size / 2) / slack))

    return round(frac(cx, ncw, w), 3), round(frac(cy, nch, h), 3)


# ---------------------------------------------------------------- база

def _check(kind: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"неизвестный тип картинки: {kind}")


async def init_images_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS profile_images (
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                data BLOB NOT NULL,
                updated_at INTEGER NOT NULL,
                pos_x REAL NOT NULL DEFAULT 0.5,
                pos_y REAL NOT NULL DEFAULT 0.5,
                zoom REAL NOT NULL DEFAULT 1.0,
                PRIMARY KEY (user_id, kind)
            )"""
        )
        # миграция таблицы, созданной прошлой версией (без положения и масштаба)
        cur = await db.execute("PRAGMA table_info(profile_images)")
        cols = {row[1] for row in await cur.fetchall()}
        for col, ddl in (("pos_x", "REAL NOT NULL DEFAULT 0.5"), ("pos_y", "REAL NOT NULL DEFAULT 0.5"),
                         ("zoom", "REAL NOT NULL DEFAULT 1.0")):
            if col not in cols:
                await db.execute(f"ALTER TABLE profile_images ADD COLUMN {col} {ddl}")
        await db.commit()


async def get_image(user_id: int, kind: str) -> bytes | None:
    _check(kind)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT data FROM profile_images WHERE user_id = ? AND kind = ?", (user_id, kind))
        row = await cur.fetchone()
    return bytes(row[0]) if row else None


async def has_image(user_id: int, kind: str) -> bool:
    _check(kind)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT 1 FROM profile_images WHERE user_id = ? AND kind = ?", (user_id, kind))
        return await cur.fetchone() is not None


async def save_image(user_id: int, kind: str, data: bytes) -> None:
    """Сохраняет картинку; положение и масштаб баннера сбрасываются (по центру, zoom 1)."""
    _check(kind)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO profile_images (user_id, kind, data, updated_at) VALUES (?, ?, ?, ?)",
            (user_id, kind, data, int(time.time())),
        )
        await db.commit()


async def get_banner(user_id: int):
    """(исходник, pos_x, pos_y, zoom) или None."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT data, pos_x, pos_y, zoom FROM profile_images WHERE user_id = ? AND kind = 'banner'", (user_id,))
        row = await cur.fetchone()
    return (bytes(row[0]), float(row[1]), float(row[2]), float(row[3])) if row else None


async def set_banner_view(user_id: int, px: float, py: float, zoom: float) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE profile_images SET pos_x = ?, pos_y = ?, zoom = ? WHERE user_id = ? AND kind = 'banner'",
            (px, py, zoom, user_id),
        )
        await db.commit()


async def delete_image(user_id: int, kind: str) -> None:
    _check(kind)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM profile_images WHERE user_id = ? AND kind = ?", (user_id, kind))
        await db.commit()