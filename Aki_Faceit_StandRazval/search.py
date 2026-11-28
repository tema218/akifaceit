"""Поиск игроков: кнопка «🔍 Поиск» в главном меню (доступна всем).

Игрок вводит Telegram ID, игровой ID или ник — бот присылает карточку профиля найденного игрока.
Админам в подписи дополнительно показывается Telegram ID.

Ники уникальны (без учёта регистра, в том числе для кириллицы): nick_taken() проверяется при регистрации
(bot.py) и при смене ника (settings.py).

bot.py подставляет сюда build_profile_image.
"""
import contextlib
import html

import aiosqlite
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message,
)

import admin
import cleanup
import i18n
import features
from i18n import t
from shop import DB_PATH

router = Router()
build_profile_image = None   # async (bot, user_id, theme=None) -> (jpeg_bytes, data) | None
MAX_QUERY = 32
MAX_PICK = 6


class SearchFlow(StatesGroup):
    query = State()


def _key(s: str) -> str:
    """Ключ сравнения ников: без регистра и лишних пробелов (SQLite lower() не знает кириллицу — сравниваем в Python)."""
    return " ".join(s.split()).casefold()


async def nick_taken(nick: str, exclude_user_id: int | None = None) -> bool:
    """Занят ли ник другим игроком (себя можно исключить — например, чтобы сменить регистр своего ника)."""
    k = _key(nick)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id, nickname FROM players")
        rows = await cur.fetchall()
    return any(uid != exclude_user_id and _key(n) == k for uid, n in rows)


async def find_players(query: str) -> list[tuple[int, str]]:
    """[(user_id, nickname)] — по Telegram ID, игровому ID или нику (точное совпадение)."""
    k = _key(query)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id, nickname, game_id FROM players")
        rows = await cur.fetchall()
    # Игровой ID — строковый идентификатор: он может содержать буквы.
    # Telegram ID остаётся числовым, поэтому проверяется отдельно.
    digits = query.isdigit()
    found = [(uid, nick) for uid, nick, gid in rows
             if (str(gid) == query) or (digits and str(uid) == query) or _key(nick) == k]
    return found[:MAX_PICK]


async def _is_player(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT 1 FROM players WHERE user_id = ?", (user_id,))
        return await cur.fetchone() is not None


def _prompt_kb(lang):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t(lang, "back"), callback_data="play:back")]])


def _result_kb(lang):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t(lang, "srch_again_b"), callback_data="menu:search")],
        [InlineKeyboardButton(text=t(lang, "back"), callback_data="profile:back")],   # присылает главное меню, фото удаляется
    ])


async def show_profile(bot, chat_id: int, viewer_id: int, target_id: int) -> bool:
    result = await build_profile_image(bot, target_id)
    if result is None:
        return False
    image, _ = result
    lang = await i18n.get_lang(viewer_id)
    caption = t(lang, "profile_caption", season=features.season_number_for_key(features.current_season_key()))
    if admin.is_admin(viewer_id):
        caption += f"\n🆔 TG ID: <code>{target_id}</code>"
    await bot.send_photo(chat_id, BufferedInputFile(image, filename="profile.jpg"),
                         caption=caption, reply_markup=_result_kb(lang))
    return True


@router.callback_query(F.data == "menu:search")
async def open_search(call: CallbackQuery, state: FSMContext):
    lang = await i18n.get_lang(call.from_user.id)
    if not await _is_player(call.from_user.id):
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    await state.clear()
    await state.set_state(SearchFlow.query)
    if call.message.text is not None:
        with contextlib.suppress(TelegramBadRequest):
            await call.message.edit_text(t(lang, "srch_prompt"), reply_markup=_prompt_kb(lang))
    else:       # нажали под фото профиля — его в текст не превратить
        await call.message.answer(t(lang, "srch_prompt"), reply_markup=_prompt_kb(lang))
        with contextlib.suppress(TelegramBadRequest):
            await call.message.delete()
    await call.answer()


@router.message(SearchFlow.query, F.text, ~F.text.startswith("/"))
async def got_query(message: Message, state: FSMContext):
    lang = await i18n.get_lang(message.from_user.id)
    query = message.text.strip()
    if not 1 <= len(query) <= MAX_QUERY:
        await cleanup.temp_reply(message, t(lang, "srch_bad"))
        return
    found = await find_players(query)
    if not found:
        await cleanup.temp_reply(message, t(lang, "srch_notfound"))
        return
    await state.clear()
    if len(found) == 1:
        if not await show_profile(message.bot, message.chat.id, message.from_user.id, found[0][0]):
            await cleanup.temp_reply(message, t(lang, "srch_notfound"))
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=nick[:30], callback_data=f"srch:pick:{uid}")] for uid, nick in found
    ] + [[InlineKeyboardButton(text=t(lang, "back"), callback_data="play:back")]])
    await message.answer(t(lang, "srch_pick"), reply_markup=kb)


@router.callback_query(F.data.regexp(r"^srch:pick:\d+$"))
async def pick(call: CallbackQuery, state: FSMContext):
    await state.clear()
    lang = await i18n.get_lang(call.from_user.id)
    if not await show_profile(call.bot, call.message.chat.id, call.from_user.id, int(call.data.split(":")[2])):
        await call.answer(t(lang, "srch_notfound"), show_alert=True)
        return
    await call.answer()


@router.message(SearchFlow.query, ~F.text)      # команды (/start и т.п.) сюда не попадают
async def wrong_input(message: Message):
    await cleanup.temp_reply(message, t(await i18n.get_lang(message.from_user.id), "srch_bad"))


i18n._T.update({
    "m_search": ("🔍 Поиск", "🔍 Search"),
    "srch_prompt": ("🔍 <b>Поиск игрока</b>\n\nВведи ник, игровой ID или Telegram ID:",
                    "🔍 <b>Player search</b>\n\nEnter a nickname, in-game ID or Telegram ID:"),
    "srch_bad": ("❌ Отправь текстом ник или ID (до 32 символов).",
                 "❌ Send a nickname or an ID as text (up to 32 characters)."),
    "srch_notfound": ("❌ Игрок не найден. Проверь ник или ID и попробуй ещё раз.",
                      "❌ Player not found. Check the nickname or ID and try again."),
    "srch_pick": ("Найдено несколько игроков — выбери нужного:", "Several players found — pick one:"),
    "srch_again_b": ("🔍 Новый поиск", "🔍 New search"),
    "nick_taken": ("❌ Этот ник уже занят. Придумай другой.", "❌ This nickname is already taken. Pick another one."),
})
