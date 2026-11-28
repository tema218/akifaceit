"""Настройки: язык интерфейса (RU/EN), смена ника, смена игрового ID (раз в 15 дней), аватарка (всем), тема профиля и баннер (только Premium).

Тема выбирается на «живом» превью: бот присылает карточку профиля, а кнопки под ней
меняют картинку на месте. Аватарка и баннер загружаются фото (или файлом-картинкой),
после загрузки бот показывает обновлённую карточку профиля.
bot.py подставляет сюда open_main_menu и build_profile_image.
"""
import asyncio
import html
import io
import logging
import time

import aiosqlite
from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, Message,
)

import cleanup
import i18n
import mapveto
import profile_images
import search
from game_id_utils import is_valid_game_id
from shop import DB_PATH, fmt_date, get_premium_until
from i18n import LANGS, t
from themes import DEFAULT_THEME, THEMES, theme_title

router = Router()

ID_COOLDOWN_DAYS = 15
ID_COOLDOWN = ID_COOLDOWN_DAYS * 86400

# подставляются из bot.py
open_main_menu = None       # async (message, user_id, edit=False)
build_profile_image = None  # async (bot, user_id, theme=None) -> (jpeg_bytes, data) | None


class SettingsFlow(StatesGroup):
    nickname = State()
    game_id = State()
    game_id_confirm = State()
    avatar = State()
    banner = State()


# ---------------------------------------------------------------- база

async def get_settings(user_id: int):
    """(nickname, game_id, profile_theme, game_id_changed_at) или None."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT nickname, game_id, profile_theme, game_id_changed_at FROM players WHERE user_id = ?",
            (user_id,),
        )
        return await cur.fetchone()


def id_cooldown_left(changed_at: int) -> int:
    """Сколько секунд осталось до следующей смены ID (0 — можно менять)."""
    return max(0, int(changed_at) + ID_COOLDOWN - int(time.time()))


def fmt_left(seconds: int, lang: str = "ru") -> str:
    days, rest = divmod(seconds, 86400)
    hours = -(-rest // 3600)
    if hours == 24:
        days, hours = days + 1, 0
    d, h = t(lang, "days_short"), t(lang, "hours_short")
    if days and hours:
        return f"{days} {d} {hours} {h}"
    if days:
        return f"{days} {d}"
    return f"{max(hours, 1)} {h}"


async def effective_theme(user_id: int, stored: str) -> str:
    """Без активного Premium всегда тема по умолчанию (выбор сохраняется на случай продления)."""
    if stored in THEMES and await get_premium_until(user_id) > time.time():
        return stored
    return DEFAULT_THEME


# ---------------------------------------------------------------- главный экран настроек

async def settings_text(user_id: int, note: str | None = None) -> str:
    lang = await i18n.get_lang(user_id)
    row = await get_settings(user_id)
    nickname, game_id, theme, changed_at = row
    premium_until = await get_premium_until(user_id)
    premium = premium_until > time.time()
    theme_name = theme_title(await effective_theme(user_id, theme), lang)
    left = id_cooldown_left(changed_at)
    id_note = t(lang, "id_wait", left=fmt_left(left, lang)) if left else t(lang, "id_free")
    has_avatar = await profile_images.has_image(user_id, "avatar")
    has_banner = await profile_images.has_image(user_id, "banner")
    locked = "" if premium else t(lang, "premium_only")
    # свой баннер сохраняется на случай продления, но без Premium не показывается
    banner_val = t(lang, "banner_own") if premium and has_banner else t(lang, "banner_std")
    lines = [
        t(lang, "st_title"), "",
        t(lang, "st_nick", v=html.escape(nickname)),
        t(lang, "st_id", v=html.escape(game_id), note=id_note),
        t(lang, "st_avatar", v=t(lang, "avatar_own" if has_avatar else "avatar_tg")),
        t(lang, "st_banner", v=banner_val) + locked,
        t(lang, "st_theme", v=theme_name) + locked,
        t(lang, "st_lang", v=LANGS[lang]),
    ]
    if premium:
        lines.append(t(lang, "st_cap", v=t(lang, "cap_on" if await mapveto.get_priority(user_id) else "cap_off")))
        lines.append(t(lang, "st_host", v=t(lang, "cap_on" if await mapveto.get_host_priority(user_id) else "cap_off")))
    if note:
        lines += ["", note]
    return "\n".join(lines)


async def settings_kb(user_id: int) -> InlineKeyboardMarkup:
    lang = await i18n.get_lang(user_id)
    premium = await get_premium_until(user_id) > time.time()
    lock = "" if premium else " 🔒"
    rows = [
        [InlineKeyboardButton(text=t(lang, "b_nick"), callback_data="settings:nick")],
        [InlineKeyboardButton(text=t(lang, "b_id"), callback_data="settings:id")],
        [InlineKeyboardButton(text=t(lang, "b_avatar"), callback_data="settings:avatar")],
        [InlineKeyboardButton(text=t(lang, "b_banner") + lock, callback_data="settings:banner")],
        [InlineKeyboardButton(text=t(lang, "b_theme") + lock, callback_data="theme:open")],
        [InlineKeyboardButton(text="🏆 Достижения" if lang == "ru" else "🏆 Achievements", callback_data="feat:achievements")],
        [InlineKeyboardButton(text="🔔 Уведомления" if lang == "ru" else "🔔 Notifications", callback_data="feat:notifications")],
        [InlineKeyboardButton(text=t(lang, "b_lang"), callback_data="lang:open")],
        [InlineKeyboardButton(text=t(lang, "back"), callback_data="settings:back")],
    ]
    if premium:     # переключатель приоритета капитана — только для Premium, перед кнопкой языка
        rows.insert(-2, [InlineKeyboardButton(text=t(lang, "b_cap"), callback_data="settings:cap")])
        rows.insert(-2, [InlineKeyboardButton(text=t(lang, "b_host"), callback_data="settings:host")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def back_to_settings_kb(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t(lang, "back"), callback_data="settings:menu")],
    ])


async def show_settings(call: CallbackQuery, note: str | None = None) -> None:
    """Экран настроек на месте нажатой кнопки (если это фото-превью темы — новым сообщением)."""
    uid = call.from_user.id
    text, kb = await settings_text(uid, note), await settings_kb(uid)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" in str(e):
            return
        await call.message.answer(text, reply_markup=kb)
        try:
            await call.message.delete()
        except TelegramBadRequest:
            pass


@router.callback_query(F.data == "menu:settings")
@router.callback_query(F.data == "settings:menu")
async def open_settings(call: CallbackQuery, state: FSMContext):
    await state.clear()
    if await get_settings(call.from_user.id) is None:
        await call.answer(t(await i18n.get_lang(call.from_user.id), "start_first"), show_alert=True)
        return
    await show_settings(call)
    await call.answer()


@router.callback_query(F.data == "settings:back")
async def settings_back(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    if open_main_menu is not None:
        await open_main_menu(call.message, call.from_user.id, edit=True)


# ---------------------------------------------------------------- приоритет капитана (Premium)

@router.callback_query(F.data == "settings:cap")
async def cap_toggle(call: CallbackQuery):
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    if await get_settings(uid) is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    if await get_premium_until(uid) <= time.time():
        await call.answer(t(lang, "cap_need_premium"), show_alert=True)
        return
    new = not await mapveto.get_priority(uid)
    await mapveto.set_priority(uid, new)
    await call.answer()
    await show_settings(call, t(lang, "cap_on_done" if new else "cap_off_done"))


@router.callback_query(F.data == "settings:host")
async def host_toggle(call: CallbackQuery):
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    if await get_settings(uid) is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    if await get_premium_until(uid) <= time.time():
        await call.answer(t(lang, "host_need_premium"), show_alert=True)
        return
    new = not await mapveto.get_host_priority(uid)
    await mapveto.set_host_priority(uid, new)
    await call.answer()
    await show_settings(call, t(lang, "host_on_done" if new else "host_off_done"))


# ---------------------------------------------------------------- язык интерфейса (всем)

def lang_kb(current: str) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=("✅ " if code == current else "") + name, callback_data=f"lang:set:{code}")]
            for code, name in LANGS.items()]
    rows.append([InlineKeyboardButton(text=t(current, "back"), callback_data="settings:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "lang:open")
async def lang_open(call: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = call.from_user.id
    if await get_settings(uid) is None:
        await call.answer(t(await i18n.get_lang(uid), "start_first"), show_alert=True)
        return
    lang = await i18n.get_lang(uid)
    await call.message.edit_text(t(lang, "lang_text"), reply_markup=lang_kb(lang))
    await call.answer()


@router.callback_query(F.data.regexp(r"^lang:set:(ru|en)$"))
async def lang_set(call: CallbackQuery):
    uid = call.from_user.id
    new = call.data.split(":")[2]
    if await get_settings(uid) is None:
        await call.answer(t(await i18n.get_lang(uid), "start_first"), show_alert=True)
        return
    if new == await i18n.get_lang(uid):
        await call.answer(t(new, "lang_same"))
        return
    await i18n.set_lang(uid, new)
    await call.answer()
    await show_settings(call, t(new, "lang_changed"))


# ---------------------------------------------------------------- смена ника

@router.callback_query(F.data == "settings:nick")
async def nick_start(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(SettingsFlow.nickname)
    lang = await i18n.get_lang(call.from_user.id)
    await call.message.edit_text(t(lang, "nick_prompt"), reply_markup=back_to_settings_kb(lang))
    await call.answer()


@router.message(SettingsFlow.nickname, F.text, ~F.text.startswith("/"))
async def nick_receive(message: Message, state: FSMContext):
    nick = message.text.strip()
    lang = await i18n.get_lang(message.from_user.id)
    if not 2 <= len(nick) <= 20:
        await cleanup.temp_reply(message, t(lang, "nick_bad"))
        return
    if await search.nick_taken(nick, exclude_user_id=message.from_user.id):
        await cleanup.temp_reply(message, t(lang, "nick_taken"))
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE players SET nickname = ? WHERE user_id = ?", (nick, message.from_user.id))
        await db.commit()
    await state.clear()
    await message.answer(
        await settings_text(message.from_user.id, t(lang, "nick_done", v=html.escape(nick))),
        reply_markup=await settings_kb(message.from_user.id),
    )


# ---------------------------------------------------------------- смена ID

@router.callback_query(F.data == "settings:id")
async def id_start(call: CallbackQuery, state: FSMContext):
    lang = await i18n.get_lang(call.from_user.id)
    row = await get_settings(call.from_user.id)
    if row is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    left = id_cooldown_left(row[3])
    if left:
        await call.answer(
            t(lang, "id_cooldown", days=ID_COOLDOWN_DAYS, left=fmt_left(left, lang),
              date=fmt_date(int(time.time()) + left)),
            show_alert=True,
        )
        return
    await state.clear()
    await state.set_state(SettingsFlow.game_id)
    await call.message.edit_text(t(lang, "id_prompt", days=ID_COOLDOWN_DAYS), reply_markup=back_to_settings_kb(lang))
    await call.answer()


@router.message(SettingsFlow.game_id, F.text, ~F.text.startswith("/"))
async def id_receive(message: Message, state: FSMContext):
    new_id = message.text.strip()
    lang = await i18n.get_lang(message.from_user.id)
    if not is_valid_game_id(new_id):
        await cleanup.temp_reply(message, t(lang, "id_bad"))
        return
    row = await get_settings(message.from_user.id)
    if row is None:
        await state.clear()
        return
    if new_id == row[1]:
        await cleanup.temp_reply(message, t(lang, "id_same"))
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT 1 FROM players WHERE game_id = ?", (new_id,))
        taken = await cur.fetchone()
    if taken:
        await cleanup.temp_reply(message, t(lang, "id_taken"))
        return
    await state.update_data(new_id=new_id)
    await state.set_state(SettingsFlow.game_id_confirm)
    await message.answer(
        t(lang, "id_confirm_q", old=html.escape(row[1]), new=html.escape(new_id), days=ID_COOLDOWN_DAYS),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t(lang, "b_confirm"), callback_data="settings:idok")],
            [InlineKeyboardButton(text=t(lang, "b_cancel"), callback_data="settings:menu")],
        ]),
    )


@router.callback_query(SettingsFlow.game_id_confirm, F.data == "settings:idok")
async def id_confirm(call: CallbackQuery, state: FSMContext):
    lang = await i18n.get_lang(call.from_user.id)
    data = await state.get_data()
    new_id = data.get("new_id")
    row = await get_settings(call.from_user.id)
    if not new_id or row is None:
        await state.clear()
        await call.answer(t(lang, "stale"), show_alert=True)
        return
    if id_cooldown_left(row[3]):
        await state.clear()
        await call.answer(t(lang, "id_recent"), show_alert=True)
        await show_settings(call)
        return
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "UPDATE players SET game_id = ?, game_id_changed_at = ? WHERE user_id = ?",
                (new_id, int(time.time()), call.from_user.id),
            )
            await db.commit()
    except aiosqlite.IntegrityError:
        await state.set_state(SettingsFlow.game_id)
        await call.message.edit_text(t(lang, "id_taken_now"), reply_markup=back_to_settings_kb(lang))
        await call.answer()
        return
    await state.clear()
    await call.answer(t(lang, "id_changed_toast"))
    await show_settings(call, t(lang, "id_changed", v=html.escape(new_id)))


@router.message(SettingsFlow.nickname)
@router.message(SettingsFlow.game_id)
async def settings_text_only(message: Message):
    if message.text and message.text.startswith("/"):
        return
    await cleanup.temp_reply(message, t(await i18n.get_lang(message.from_user.id), "text_only"))


# ---------------------------------------------------------------- аватарка (всем) и баннер (Premium)

def image_kb(kind: str, has_custom: bool, lang: str = "ru") -> InlineKeyboardMarkup:
    rows = []
    if has_custom and kind == "banner":
        rows.append([InlineKeyboardButton(text=t(lang, "b_banner_pos"), callback_data="bnr:edit")])
    if has_custom:
        rows.append([InlineKeyboardButton(text=t(lang, f"{kind}_reset_b"), callback_data=f"settings:{kind}_reset")])
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="settings:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _start_image(call: CallbackQuery, state: FSMContext, kind: str) -> None:
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    if await get_settings(uid) is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    if kind == "banner" and await get_premium_until(uid) <= time.time():
        await call.answer(t(lang, "banner_need_premium"), show_alert=True)
        return
    await state.clear()
    await state.set_state(SettingsFlow.avatar if kind == "avatar" else SettingsFlow.banner)
    await call.message.edit_text(
        t(lang, f"{kind}_text"), reply_markup=image_kb(kind, await profile_images.has_image(uid, kind), lang),
    )
    await call.answer()


@router.callback_query(F.data == "settings:avatar")
async def avatar_start(call: CallbackQuery, state: FSMContext):
    await _start_image(call, state, "avatar")


@router.callback_query(F.data == "settings:banner")
async def banner_start(call: CallbackQuery, state: FSMContext):
    await _start_image(call, state, "banner")


@router.callback_query(F.data.regexp(r"^settings:(avatar|banner)_reset$"))
async def image_reset(call: CallbackQuery, state: FSMContext):
    kind = call.data.split(":")[1].removesuffix("_reset")
    await state.clear()
    await profile_images.delete_image(call.from_user.id, kind)
    lang = await i18n.get_lang(call.from_user.id)
    await call.answer(t(lang, "ok_toast"))
    await show_settings(call, t(lang, f"{kind}_reset_done"))


async def _receive_image(message: Message, state: FSMContext, kind: str) -> None:
    uid = message.from_user.id
    lang = await i18n.get_lang(uid)
    if kind == "banner" and await get_premium_until(uid) <= time.time():
        await state.clear()
        await message.answer(
            await settings_text(uid, t(lang, "banner_premium_ended")),
            reply_markup=await settings_kb(uid),
        )
        return
    if message.photo:
        src = message.photo[-1]
    else:
        src = message.document
        if not (src.mime_type or "").startswith("image/"):
            await cleanup.temp_reply(message, t(lang, "not_image"))
            return
    if (src.file_size or 0) > profile_images.MAX_FILE_BYTES:
        await cleanup.temp_reply(message, t(lang, "too_big"))
        return
    buf = io.BytesIO()
    try:
        await message.bot.download(src, destination=buf)
    except TelegramAPIError:
        await cleanup.temp_reply(message, t(lang, "download_fail"))
        return
    process = profile_images.process_avatar if kind == "avatar" else profile_images.process_banner
    try:
        data = await asyncio.to_thread(process, buf.getvalue())
    except Exception:
        await cleanup.temp_reply(message, t(lang, "read_fail"))
        return
    await profile_images.save_image(uid, kind, data)
    try:  # присланную картинку сразу убираем из чата (она уже сохранена в базе)
        await message.delete()
    except TelegramAPIError:
        pass
    await state.clear()
    try:  # показываем обновлённую карточку профиля
        result = await build_profile_image(message.bot, uid)
    except Exception:
        logging.exception("settings: не удалось нарисовать профиль после загрузки картинки")
        result = None
    if result is None:
        await message.answer(await settings_text(uid, t(lang, f"{kind}_done")), reply_markup=await settings_kb(uid))
        return
    image, _ = result
    if kind == "banner":  # сразу даём подвинуть картинку
        caption, kb = f"{t(lang, 'banner_done')}\n\n{t(lang, 'bnr_text')}", banner_editor_kb(lang)
    else:
        caption, kb = f"{t(lang, 'avatar_done')}\n\n{t(lang, 'profile_now')}", back_to_settings_kb(lang)
    await message.answer_photo(BufferedInputFile(image, filename="profile.jpg"), caption=caption, reply_markup=kb)


@router.message(SettingsFlow.avatar, F.photo | F.document)
async def avatar_receive(message: Message, state: FSMContext):
    await _receive_image(message, state, "avatar")


@router.message(SettingsFlow.banner, F.photo | F.document)
async def banner_receive(message: Message, state: FSMContext):
    await _receive_image(message, state, "banner")


@router.message(SettingsFlow.avatar, F.text, ~F.text.startswith("/"))
@router.message(SettingsFlow.avatar, F.sticker | F.video | F.voice | F.audio | F.video_note | F.animation)
@router.message(SettingsFlow.banner, F.text, ~F.text.startswith("/"))
@router.message(SettingsFlow.banner, F.sticker | F.video | F.voice | F.audio | F.video_note | F.animation)
async def image_expected(message: Message):
    await cleanup.temp_reply(message, t(await i18n.get_lang(message.from_user.id), "image_expected"))


# ---- положение баннера: стрелки и масштаб на «живом» превью профиля (как выбор темы)

BANNER_STEP = 0.1     # шаг сдвига — доля свободного места картинки по этой оси
ZOOM_STEP = 0.25
ZOOM_MAX = 3.0


def banner_editor_kb(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬆️", callback_data="bnr:up")],
        [
            InlineKeyboardButton(text="⬅️", callback_data="bnr:left"),
            InlineKeyboardButton(text=t(lang, "b_center"), callback_data="bnr:center"),
            InlineKeyboardButton(text="➡️", callback_data="bnr:right"),
        ],
        [InlineKeyboardButton(text="⬇️", callback_data="bnr:down")],
        [
            InlineKeyboardButton(text=t(lang, "b_zout"), callback_data="bnr:zout"),
            InlineKeyboardButton(text=t(lang, "b_zin"), callback_data="bnr:zin"),
        ],
        [InlineKeyboardButton(text=t(lang, "b_done"), callback_data="bnr:done")],
    ])


def _clamp01(v: float) -> float:
    return min(1.0, max(0.0, round(v, 3)))


@router.callback_query(F.data == "bnr:edit")
async def banner_edit_open(call: CallbackQuery):
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    if await get_premium_until(uid) <= time.time():
        await call.answer(t(lang, "bnr_need_premium"), show_alert=True)
        return
    if not await profile_images.has_image(uid, "banner"):
        await call.answer(t(lang, "bnr_upload_first"), show_alert=True)
        return
    await call.answer()
    result = await build_profile_image(call.bot, uid)
    if result is None:
        return
    image, _ = result
    await call.message.answer_photo(
        BufferedInputFile(image, filename="profile.jpg"), caption=t(lang, "bnr_text"),
        reply_markup=banner_editor_kb(lang),
    )
    try:  # окно настроек обычно удаляется автоочисткой, это страховка
        await call.message.delete()
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.regexp(r"^bnr:(up|down|left|right|center|zin|zout)$"))
async def banner_adjust(call: CallbackQuery):
    uid = call.from_user.id
    action = call.data.split(":")[1]
    lang = await i18n.get_lang(uid)
    if await get_premium_until(uid) <= time.time():
        await call.answer(t(lang, "bnr_premium_ended"), show_alert=True)
        return
    stored = await profile_images.get_banner(uid)
    if stored is None:
        await call.answer(t(lang, "bnr_upload_first"), show_alert=True)
        return
    raw, px, py, zoom = stored
    sx, sy = profile_images.banner_slack(raw, zoom)
    nx, ny, nz = px, py, zoom
    if action in ("left", "right", "up", "down"):
        horizontal = action in ("left", "right")
        if (sx if horizontal else sy) < 2:  # по этой оси картинка уже вписана впритык
            await call.answer(t(lang, "bnr_axis_full"), show_alert=True)
            return
        # стрелка двигает КАРТИНКУ: вверх/влево — значит рамка обрезки смещается вниз/вправо
        step = BANNER_STEP if action in ("up", "left") else -BANNER_STEP
        if horizontal:
            nx = _clamp01(px + step)
        else:
            ny = _clamp01(py + step)
        if (nx, ny) == (px, py):
            await call.answer(t(lang, "bnr_edge"))
            return
    elif action == "center":
        nx = ny = 0.5
        if (nx, ny) == (px, py):
            await call.answer(t(lang, "bnr_centered"))
            return
    else:
        nz = min(ZOOM_MAX, zoom + ZOOM_STEP) if action == "zin" else max(1.0, zoom - ZOOM_STEP)
        if nz == zoom:
            await call.answer(t(lang, "bnr_zoom_max" if action == "zin" else "bnr_zoom_min"))
            return
        nx, ny = profile_images.rezoom(raw, px, py, zoom, nz)
    await profile_images.set_banner_view(uid, nx, ny, nz)
    await call.answer()
    result = await build_profile_image(call.bot, uid)
    if result is None:
        return
    image, _ = result
    try:
        await call.message.edit_media(
            InputMediaPhoto(media=BufferedInputFile(image, filename="profile.jpg"),
                            caption=t(lang, "bnr_text"), parse_mode="HTML"),
            reply_markup=banner_editor_kb(lang),
        )
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise


@router.callback_query(F.data == "bnr:done")
async def banner_done(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    await call.answer(t(lang, "bnr_saved_toast"))
    await show_settings(call, t(lang, "bnr_saved"))


# ---------------------------------------------------------------- тема профиля (Premium)

def theme_caption(current: str, lang: str = "ru") -> str:
    return t(lang, "theme_caption", v=theme_title(current, lang))


def theme_kb(current: str, lang: str = "ru") -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(text=("✅ " if key == current else "") + theme_title(key, lang),
                             callback_data=f"theme:set:{key}")
        for key in THEMES
    ]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="settings:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "theme:open")
async def theme_open(call: CallbackQuery, state: FSMContext):
    await state.clear()
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    row = await get_settings(uid)
    if row is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    if await get_premium_until(uid) <= time.time():
        await call.answer(t(lang, "theme_need_premium"), show_alert=True)
        return
    current = await effective_theme(uid, row[2])
    await call.answer()
    result = await build_profile_image(call.bot, uid, current)
    if result is None:
        return
    image, _ = result
    await call.message.answer_photo(
        BufferedInputFile(image, filename="profile.jpg"),
        caption=theme_caption(current, lang), reply_markup=theme_kb(current, lang),
    )
    try:  # окно настроек обычно удаляется автоочисткой, это страховка
        await call.message.delete()
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.regexp(r"^theme:set:\w+$"))
async def theme_set(call: CallbackQuery):
    uid = call.from_user.id
    key = call.data.split(":")[2]
    lang = await i18n.get_lang(uid)
    row = await get_settings(uid)
    if row is None or key not in THEMES:
        await call.answer(t(lang, "theme_unavailable"), show_alert=True)
        return
    if await get_premium_until(uid) <= time.time():
        await call.answer(t(lang, "theme_premium_ended"), show_alert=True)
        return
    if key == await effective_theme(uid, row[2]):
        await call.answer(t(lang, "theme_same"))
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE players SET profile_theme = ? WHERE user_id = ?", (key, uid))
        await db.commit()
    await call.answer()
    result = await build_profile_image(call.bot, uid, key)
    if result is None:
        return
    image, _ = result
    try:
        await call.message.edit_media(
            InputMediaPhoto(media=BufferedInputFile(image, filename="profile.jpg"),
                            caption=theme_caption(key, lang), parse_mode="HTML"),
            reply_markup=theme_kb(key, lang),
        )
    except TelegramBadRequest as e:
        if "not modified" not in str(e):
            raise