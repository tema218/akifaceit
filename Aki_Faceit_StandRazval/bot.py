import asyncio
import html
import io
import itertools
import json
import logging
import os
import random
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

import aiosqlite
from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    BufferedInputFile,
    BotCommand,
    BotCommandScopeChat,
    BotCommandScopeDefault,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    ReplyKeyboardRemove,
)
from dotenv import load_dotenv

import admin
import clans
import cleanup
import features
import tournaments
import i18n
import mapveto
import profile_images
import results
import search
import settings
import shop
import support
from game_id_utils import is_valid_game_id
from elo import START_ELO, get_level
from i18n import t
from profile_card import render_profile
from themes import DEFAULT_THEME, THEMES
from shop import DB_PATH, fmt_date, get_premium_until

load_dotenv(Path(__file__).resolve().with_name(".env"))
TOKEN = os.getenv("BOT_TOKEN")

BOT_NAME = "Aki faceit"
BOT_EMOJI = "🔫"
# file_id стикера (калаш и т.п.). Если задан в .env, бот отправит его перед приветствием
STICKER_FILE_ID = os.getenv("STICKER_FILE_ID")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))   # права администратора: поддержка, /givepremium
# Создатель проекта: в профиле у него плашка OWNER (вместо ADMIN), админские права при этом
# остаются за ADMIN_ID. Можно переопределить в .env: OWNER_ID=...
OWNER_ID = admin.OWNER_ID


def guess_lang(user) -> str:
    """Язык для тех, кого ещё нет в базе (регистрация): английский, если в Telegram стоит английский."""
    return "en" if ((getattr(user, "language_code", None) or "").lower().startswith("en")) else "ru"


def build_greeting(nickname: str, new_user: bool, lang: str = "ru") -> str:
    nick = html.escape(nickname)
    hello = t(lang, "hello_new" if new_user else "hello_back")
    return (
        f"<blockquote>{BOT_EMOJI} <b>{html.escape(BOT_NAME)}</b></blockquote>\n\n"
        f"<blockquote>{hello}, <b>{nick}</b></blockquote>\n\n"
        f"{t(lang, 'pick_action')}"
    )

# (ключ текста кнопки в i18n, callback_data)
MENU_BUTTONS: list[list[tuple[str, str]]] = [
    [("m_play", "menu:play")],
    [("m_profile", "menu:profile"), ("m_party", "menu:party")],
    [("m_clans", "menu:clans")],
    [("m_rules", "menu:rules"), ("m_rating", "menu:rating")],
    [("m_shop", "menu:shop"), ("m_settings", "menu:settings")],
    [("m_support", "menu:support"), ("m_search", "menu:search")],
]

router = Router()


class Reg(StatesGroup):
    nickname = State()
    game_id = State()
    device = State()


# устройство игрока: callback_data -> подпись на карточке профиля
DEVICES = {"mobile": "MOBILE", "pc": "PC"}


def main_menu(lang: str = "ru", user_id: int | None = None) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=t(lang, key), callback_data=d) for key, d in row]
        for row in MENU_BUTTONS
    ]
    if user_id is not None and admin.is_admin(user_id):   # кнопка админ-панели — только админам и владельцу
        rows.append([InlineKeyboardButton(text=t(lang, "m_admin"), callback_data="menu:admin")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def configure_bot_commands(bot: Bot) -> None:
    """Публикует команды в меню Telegram. /admin и /off видны только администраторам."""
    public_commands = [
        BotCommand(command="start", description="Открыть главное меню"),
        BotCommand(command="help", description="Помощь и список команд"),
    ]
    admin_commands = public_commands + [
        BotCommand(command="admin", description="Админ-панель"),
        BotCommand(command="off", description="Завершить активный матч"),
    ]
    try:
        await bot.set_my_commands(public_commands, scope=BotCommandScopeDefault())
    except Exception:
        # Сбой установки подсказок не должен останавливать самого бота.
        logging.exception("Не удалось установить общие команды Telegram")
    for user_id in sorted(admin.admin_ids()):
        try:
            await bot.set_my_commands(
                admin_commands, scope=BotCommandScopeChat(chat_id=user_id)
            )
        except Exception:
            logging.exception("Не удалось установить меню команд для администратора %s", user_id)


async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            f"""CREATE TABLE IF NOT EXISTS players (
                user_id INTEGER PRIMARY KEY,
                nickname TEXT NOT NULL,
                game_id TEXT NOT NULL UNIQUE,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                elo INTEGER NOT NULL DEFAULT {START_ELO},
                matches_played INTEGER NOT NULL DEFAULT 0,
                device TEXT NOT NULL DEFAULT 'MOBILE'
            )"""
        )
        # миграция для уже существующей базы
        cur = await db.execute("PRAGMA table_info(players)")
        cols = {row[1] for row in await cur.fetchall()}
        if "elo" not in cols:
            await db.execute(f"ALTER TABLE players ADD COLUMN elo INTEGER NOT NULL DEFAULT {START_ELO}")
        if "matches_played" not in cols:
            await db.execute("ALTER TABLE players ADD COLUMN matches_played INTEGER NOT NULL DEFAULT 0")
        if "device" not in cols:  # устройство, с которого играет игрок (у старых игроков — MOBILE)
            await db.execute("ALTER TABLE players ADD COLUMN device TEXT NOT NULL DEFAULT 'MOBILE'")
        if "profile_theme" not in cols:  # тема карточки профиля (меняется только с Premium)
            await db.execute(f"ALTER TABLE players ADD COLUMN profile_theme TEXT NOT NULL DEFAULT '{DEFAULT_THEME}'")
        if "game_id_changed_at" not in cols:  # unix-время последней смены игрового ID, 0 — не менялся
            await db.execute("ALTER TABLE players ADD COLUMN game_id_changed_at INTEGER NOT NULL DEFAULT 0")
        for col in ("balance", "wins", "kills", "deaths"):
            if col not in cols:
                await db.execute(f"ALTER TABLE players ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0")
        # история матчей (mode = размер команды; старые записи 3v3 сохраняются)
        await db.execute(
            """CREATE TABLE IF NOT EXISTS matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                map TEXT NOT NULL,
                mode INTEGER NOT NULL,
                won INTEGER NOT NULL,
                kills INTEGER NOT NULL,
                deaths INTEGER NOT NULL,
                rounds_won INTEGER NOT NULL,
                rounds_lost INTEGER NOT NULL,
                elo_change INTEGER NOT NULL,
                played_at TEXT NOT NULL
            )"""
        )
        await db.execute("CREATE INDEX IF NOT EXISTS idx_matches_user ON matches(user_id, played_at)")
        await db.execute("""CREATE TABLE IF NOT EXISTS ready_checks (
            pending_id INTEGER PRIMARY KEY,
            mode_size INTEGER NOT NULL,
            team_a_json TEXT NOT NULL,
            team_b_json TEXT NOT NULL,
            accepted_json TEXT NOT NULL DEFAULT '[]',
            created_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        )""")
        await db.commit()


async def fetch_nickname(user_id: int) -> str | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT nickname FROM players WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        return row[0] if row else None


async def fetch_player(user_id: int):
    """Возвращает (nickname, elo, matches_played) или None."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT nickname, elo, matches_played FROM players WHERE user_id = ?", (user_id,)
        )
        return await cur.fetchone()


async def send_greeting(message: Message, nickname: str, new_user: bool, lang: str = "ru", user_id: int | None = None):
    # убираем старую нижнюю клавиатуру, если она осталась у пользователя
    await cleanup.remove_reply_kb(message.bot, message.chat.id)
    if STICKER_FILE_ID:
        try:
            await message.answer_sticker(STICKER_FILE_ID)
        except Exception:
            logging.exception("Не удалось отправить стикер")
    # приветствие «прикрепляем» к стикеру, чтобы он не удалялся сразу же
    with cleanup.attach():
        await message.answer(build_greeting(nickname, new_user, lang), reply_markup=main_menu(lang, user_id))


async def show_main_menu(message: Message, user_id: int, edit: bool = False) -> None:
    """Главное меню без стикера: сюда ведут кнопки «Назад» из поддержки.
    `message` — любое сообщение в нужном чате, user_id — игрок, которому показываем меню.
    edit=True — заменить текст самого сообщения (для нажатия inline-кнопки)."""
    nick = await fetch_nickname(user_id)
    lang = await i18n.get_lang(user_id)
    if nick is None:
        await message.answer(t(lang, "start_first"))
        return
    if edit:
        try:
            await message.edit_text(build_greeting(nick, new_user=False, lang=lang), reply_markup=main_menu(lang, user_id))
            return
        except TelegramBadRequest:
            pass
    await cleanup.remove_reply_kb(message.bot, message.chat.id)
    await message.answer(build_greeting(nick, new_user=False, lang=lang), reply_markup=main_menu(lang, user_id))


i18n._T.update({
    "party_prem_ended_you": (
        "⭐ Premium у лидера закончился — в пати осталось место только для 2 игроков, и ты вышел из неё автоматически.",
        "⭐ The leader's Premium has ended — the party now fits only 2 players, so you were removed from it automatically."),
    "party_prem_ended": (
        "⭐ Premium у лидера закончился: игрок <b>{nick}</b> автоматически вышел из пати (максимум 2 игрока).",
        "⭐ The leader's Premium has ended: <b>{nick}</b> was automatically removed from the party (2 players max)."),
    "party_too_big": (
        "❌ В пати {n} игр., а в режиме {size}v{size} в команде только {size}. Выбери режим побольше или уменьши пати.",
        "❌ Your party has {n} players, but a team in {size}v{size} has only {size} slots. Pick a bigger mode or shrink the party."),
})

support.open_main_menu = show_main_menu
settings.open_main_menu = show_main_menu


@router.message(F.sticker, F.from_user.id == ADMIN_ID)
async def sticker_id(message: Message):
    await message.answer(f"file_id стикера:\n<code>{message.sticker.file_id}</code>")


@router.message(Command("help"), F.chat.type == "private")
async def help_command(message: Message):
    lang = await i18n.get_lang(message.from_user.id)
    if lang == "en":
        text = "📖 <b>Help</b>\n\n/start — open the main menu\n/help — show this help"
        if admin.is_admin(message.from_user.id):
            text += "\n/admin — open the admin panel\n/off — end your active match\n/off <code>Telegram ID</code> — end a player's match\n/off all — end all active matches"
    else:
        text = "📖 <b>Помощь</b>\n\n/start — открыть главное меню\n/help — показать эту справку"
        if admin.is_admin(message.from_user.id):
            text += "\n/admin — открыть админ-панель\n/off — завершить свой активный матч\n/off <code>Telegram ID</code> — завершить матч игрока\n/off all — завершить все активные матчи"
    await message.answer(text)


@router.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    drop_from_queues(message.from_user.id)
    nick = await fetch_nickname(message.from_user.id)
    if nick:
        await send_greeting(message, nick, new_user=False, lang=await i18n.get_lang(message.from_user.id),
                            user_id=message.from_user.id)
        return
    await state.set_state(Reg.nickname)
    await message.answer(t(guess_lang(message.from_user), "reg_nick"), reply_markup=ReplyKeyboardRemove())


@router.message(Reg.nickname, F.text)
async def get_nickname(message: Message, state: FSMContext):
    nick = message.text.strip()
    lang = guess_lang(message.from_user)
    if not 2 <= len(nick) <= 20:
        await cleanup.temp_reply(message, t(lang, "reg_nick_bad"))
        return
    if await search.nick_taken(nick):
        await cleanup.temp_reply(message, t(lang, "nick_taken"))
        return
    await state.update_data(nickname=nick)
    await state.set_state(Reg.game_id)
    await message.answer(t(lang, "reg_id"))


@router.message(Reg.game_id, F.text)
async def get_game_id(message: Message, state: FSMContext):
    game_id = message.text.strip()
    lang = guess_lang(message.from_user)
    if not is_valid_game_id(game_id):
        await cleanup.temp_reply(message, t(lang, "reg_id_bad"))
        return
    if await fetch_by_game_id(game_id):
        await cleanup.temp_reply(message, t(lang, "reg_id_taken"))
        return
    await state.update_data(game_id=game_id)
    await state.set_state(Reg.device)
    await message.answer(t(lang, "reg_device"), reply_markup=device_kb())


def device_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="📱 MOBILE", callback_data="dev:mobile"),
        InlineKeyboardButton(text="🖥 PC", callback_data="dev:pc"),
    ]])


@router.callback_query(Reg.device, F.data.regexp(r"^dev:\w+$"))
async def get_device(call: CallbackQuery, state: FSMContext):
    device = DEVICES.get(call.data.split(":")[1])
    data = await state.get_data()
    lang = guess_lang(call.from_user)
    if device is None or "nickname" not in data or "game_id" not in data:
        await call.answer(t(lang, "stale_start"), show_alert=True)
        return
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute(
                "INSERT INTO players (user_id, nickname, game_id, device, lang) VALUES (?, ?, ?, ?, ?)",
                (call.from_user.id, data["nickname"], data["game_id"], device, lang),
            )
            await db.commit()
    except sqlite3.IntegrityError:
        # Не путать повторную регистрацию того же Telegram-пользователя с занятым игровым ID.
        existing_nick = await fetch_nickname(call.from_user.id)
        if existing_nick:
            await state.clear()
            await call.answer("Ты уже зарегистрирован", show_alert=True)
            await send_greeting(
                call.message, existing_nick, new_user=False,
                lang=await i18n.get_lang(call.from_user.id), user_id=call.from_user.id,
            )
            return
        # Игровой ID действительно занят другим пользователем.
        await state.set_state(Reg.game_id)
        await call.message.edit_text(t(lang, "reg_id_taken_short"))
        await call.answer()
        return
    await state.clear()
    await call.answer()
    i18n._cache[call.from_user.id] = lang
    await send_greeting(call.message, data["nickname"], new_user=True, lang=lang, user_id=call.from_user.id)


@router.callback_query(F.data.regexp(r"^dev:\w+$"))
async def device_stale(call: CallbackQuery):
    await call.answer(t(await i18n.get_lang(call.from_user.id), "stale_start"), show_alert=True)


# ---------------------------------------------------------------- поиск матча

MODES = {2: "2v2", 4: "4v4", 5: "5v5"}  # режим 1v1 отключён
SEARCH_REFRESH_SECONDS = 3

@dataclass
class Searcher:
    user_id: int
    nickname: str
    elo: int
    played: int
    chat_id: int
    message_id: int
    started: float
    lang: str = "ru"
    has_photo: bool = False


queues: dict[int, dict[int, Searcher]] = {size: {} for size in MODES}
_pending_match_ids = itertools.count(1)
_pending_match_cancellations: set[int] = set()
_pending_match_actual_ids: dict[int, int] = {}


def find_queue(user_id: int) -> int | None:
    for size, q in queues.items():
        if user_id in q:
            return size
    return None


def drop_from_queues(user_id: int) -> None:
    """Удаляет из очереди только указанного игрока.

    Пати не ищет матч целиком: каждый участник самостоятельно входит в очередь.
    Если несколько участников одной пати одновременно находятся в одной очереди,
    build_units() объединит только этих ожидающих игроков в одну неделимую командную
    единицу. Остальные участники пати на подбор не влияют.
    """
    for q in queues.values():
        q.pop(user_id, None)

    # Если участник получил мут/бан во время создания pending-матча, отменяем
    # именно незавершённую сборку этого матча. Остальная пати не затрагивается.
    lock = match_locks.get(user_id)
    if lock is not None and lock.match_id < 0:
        _pending_match_cancellations.add(lock.match_id)


async def _cancel_search_screen(bot: Bot, player: Searcher, reason: str) -> None:
    """Снимает из очереди только игрока с недоступным окном поиска."""
    drop_from_queues(player.user_id)
    try:
        await bot.edit_message_text(
            reason, chat_id=player.chat_id, message_id=player.message_id,
            reply_markup=back_kb(player.lang),
        )
    except Exception:
        logging.debug("Не удалось обновить недоступное окно поиска игрока %s", player.user_id, exc_info=True)


async def verify_queue_messages(bot: Bot, size: int) -> bool:
    """Проверяет доступность всех экранов поиска до подбора матча.

    False означает временную ошибку Telegram: в этом цикле подбор пропускается,
    чтобы не отправлять игрока в матч без подтверждённого доступного экрана.
    Если недоступен экран одного игрока, снимается только этот игрок.
    """
    verified = True
    for player in list(queues[size].values()):
        if queues[size].get(player.user_id) is not player:
            continue
        try:
            await bot.edit_message_text(
                search_text(size, player), chat_id=player.chat_id, message_id=player.message_id,
                reply_markup=cancel_kb(player.lang),
            )
        except TelegramForbiddenError:
            await _cancel_search_screen(bot, player,
                "❌ Поиск отменён: бот больше не может отправлять тебе сообщения.")
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                await _cancel_search_screen(bot, player,
                    "❌ Поиск отменён: окно поиска недоступно.")
        except Exception:
            verified = False
            logging.exception("Не удалось проверить экран поиска игрока %s", player.user_id)
    return verified


# ---------------------------------------------------------------- блокировка игрока в найденном матче


@dataclass
class MatchLock:
    match_id: int
    chat_id: int
    message_id: int      # экран матча; на финальной карте это фото-сообщение
    lang: str
    has_photo: bool = False


match_locks: dict[int, MatchLock] = {}      # user_id -> блокировка (пока она есть, игрок из матча выйти не может)


class MatchLockMiddleware(BaseMiddleware):
    """Ограничивает действия участника активного матча, не мешая админам и хосту прислать скрин."""

    async def __call__(self, handler, event, data):
        user = getattr(event, "from_user", None)
        uid = int(user.id) if user else 0
        lock = match_locks.get(uid)
        if lock is None or admin.is_admin(uid):
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            payload = str(event.data or "")
            # Участники могут пользоваться голосованием матча, бан-пиком и поддержкой.
            # Администраторы уже пропущены выше и могут открыть панель даже будучи игроками.
            if payload.startswith(("veto:", "menu:support", "support:")):
                return await handler(event, data)
            try:
                await event.answer("Ты уже участвуешь в матче. Дождись подтверждения результата.", show_alert=True)
            except Exception:
                pass
            return None

        if isinstance(event, Message):
            raw_state = str(data.get("raw_state") or "")
            # Поддержка остаётся доступной из окна матча. Скриншот принимается только
            # фильтром HostPhoto в results.py, который проверяет хоста текущего матча.
            if raw_state.startswith("SupportFlow:"):
                return await handler(event, data)
            if event.photo or event.document:
                return await handler(event, data)
            try:
                await event.answer("Ты уже участвуешь в матче. Дождись подтверждения результата.")
            except Exception:
                pass
            return None

        return await handler(event, data)


@dataclass
class ReadyCheck:
    pending_id: int
    size: int
    team_a: list[Searcher]
    team_b: list[Searcher]
    accepted: set[int]
    expires_at: float
    task: asyncio.Task | None = None
    closed: bool = False
    guard: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    @property
    def players(self):
        return self.team_a + self.team_b


ready_checks: dict[int, ReadyCheck] = {}


def _ready_payload(items: list[Searcher]) -> str:
    return json.dumps([mapveto._player_payload(p) for p in items], ensure_ascii=False)


async def _save_ready_check(check: ReadyCheck) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO ready_checks(pending_id,mode_size,team_a_json,team_b_json,accepted_json,created_at,expires_at) "
            "VALUES(?,?,?,?,?,?,?) ON CONFLICT(pending_id) DO UPDATE SET accepted_json=excluded.accepted_json,expires_at=excluded.expires_at",
            (check.pending_id, check.size, _ready_payload(check.team_a), _ready_payload(check.team_b),
             json.dumps(sorted(check.accepted)), int(time.time()), int(check.expires_at)),
        )
        await db.commit()


def _ready_text(check: ReadyCheck, player: Searcher) -> str:
    accepted = check.accepted
    lines = [f"⚡ <b>Матч найден! {MODES[check.size]}</b>",
             "Подтверди готовность за 30 секунд. Если не принять матч, поиск будет временно заблокирован.", ""]
    for title, team in (("🟠 Команда T", check.team_a), ("🔵 Команда КТ", check.team_b)):
        lines.append(f"<b>{title}</b>")
        lines.extend([f"{'✅' if p.user_id in accepted else '⏳'} {html.escape(p.nickname)}" for p in team])
        lines.append("")
    left = max(0, int(check.expires_at - time.time()))
    lines.append(f"⏱ Осталось: {left} сек. · Готовы: {len(accepted)}/{len(check.players)}")
    return "\n".join(lines)


def _ready_kb(check: ReadyCheck, player: Searcher) -> InlineKeyboardMarkup:
    if player.user_id in check.accepted:
        rows = [[InlineKeyboardButton(text="✅ Готов", callback_data=f"ready:yes:{check.pending_id}")]]
    else:
        rows = [[InlineKeyboardButton(text="✅ Принять матч", callback_data=f"ready:yes:{check.pending_id}")],
                [InlineKeyboardButton(text="❌ Не принимать", callback_data=f"ready:no:{check.pending_id}")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _refresh_ready(check: ReadyCheck) -> None:
    async def one(p):
        try:
            await bot_instance.edit_message_text(
                _ready_text(check, p), chat_id=p.chat_id, message_id=p.message_id,
                reply_markup=_ready_kb(check, p),
            )
        except Exception:
            logging.exception("Не удалось обновить подтверждение готовности игрока %s", p.user_id)
    await asyncio.gather(*(one(p) for p in check.players))


bot_instance: Bot | None = None


async def _requeue_ready_players(bot: Bot, check: ReadyCheck, excluded: set[int] | None = None, message: str | None = None) -> None:
    """Возвращает в поиск всех участников, кроме тех, кто отказался/не подтвердил.

    Наказание и исключение применяются индивидуально. Присутствие игрока в пати
    не означает, что вся пати должна выйти из поиска или быть наказана вместе с ним.
    Если два оставшихся участника пати снова окажутся в одной очереди, они по-прежнему
    будут рассматриваться как одна команда.
    """
    excluded = set(excluded or set())
    for p in check.players:
        lock = match_locks.get(p.user_id)
        if lock and lock.match_id == check.pending_id:
            match_locks.pop(p.user_id, None)
        if p.user_id in excluded:
            try:
                await bot.edit_message_text(
                    message or "❌ Матч не подтверждён. Поиск временно недоступен из-за неявки.",
                    chat_id=p.chat_id, message_id=p.message_id, reply_markup=back_kb(p.lang),
                )
            except Exception:
                pass
            continue
        try:
            status = await admin.get_status(p.user_id)
            cooldown_until, _ = await features.get_match_cooldown(p.user_id)
            if status.get("banned") or status.get("muted") or cooldown_until > int(time.time()):
                continue
            queues[check.size][p.user_id] = p
            await bot.edit_message_text(
                search_text(check.size, p), chat_id=p.chat_id, message_id=p.message_id,
                reply_markup=cancel_kb(p.lang),
            )
        except Exception:
            drop_from_queues(p.user_id)
            logging.exception("Не удалось вернуть игрока %s в поиск после отмены ready-check", p.user_id)


async def _claim_ready_check(check: ReadyCheck) -> bool:
    """Атомарно закрывает ready-check: таймер, отказ и последнее подтверждение не могут сработать дважды."""
    async with check.guard:
        if check.closed or ready_checks.get(check.pending_id) is not check:
            return False
        check.closed = True
        return True


async def _remove_ready_check(check: ReadyCheck) -> None:
    ready_checks.pop(check.pending_id, None)
    if check.task and check.task is not asyncio.current_task():
        check.task.cancel()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM ready_checks WHERE pending_id=?", (check.pending_id,))
        await db.commit()


async def _ready_timeout(bot: Bot, check: ReadyCheck) -> None:
    try:
        await asyncio.sleep(max(0, check.expires_at - time.time()))
        # Если все успели принять ровно на границе таймера, запускаем матч вместо ложного таймаута.
        if len(check.accepted) == len(check.players):
            await _launch_ready_match(bot, check)
            return
        if not await _claim_ready_check(check):
            return
        missing = {p.user_id for p in check.players if p.user_id not in check.accepted}
        await _remove_ready_check(check)
        for uid in missing:
            try:
                strikes, until = await features.record_match_miss(uid, check.pending_id, "ready_timeout")
                left = max(1, (until - int(time.time()) + 59) // 60)
                await features.notify(bot, uid, "penalties",
                    f"⛔ Ты не подтвердил найденный матч. Наказание за неявку: поиск закрыт на {left} мин. (пропусков за 30 дней: {strikes}).")
            except Exception:
                logging.exception("Не удалось записать неявку игрока %s", uid)
        await _requeue_ready_players(bot, check, missing)
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.exception("Ошибка таймера подтверждения матча #%s", check.pending_id)


async def _launch_ready_match(bot: Bot, check: ReadyCheck) -> bool:
    if not await _claim_ready_check(check):
        return False
    await _remove_ready_check(check)
    match_id = None
    try:
        match_id = await mapveto.allocate_match_id(MODES[check.size], check.team_a, check.team_b)
        _pending_match_actual_ids[check.pending_id] = match_id
        await mapveto.start(bot, match_id, MODES[check.size], check.team_a, check.team_b)
        cancelled = check.pending_id in _pending_match_cancellations or any(
            match_locks.get(p.user_id) is None or match_locks[p.user_id].match_id != check.pending_id
            for p in check.players
        )
        if cancelled:
            await mapveto.discard(match_id)
            await end_match(bot, check.pending_id, "match_cancelled_admin")
            return False
        for p in check.players:
            match_locks[p.user_id] = MatchLock(match_id, p.chat_id, p.message_id, p.lang, p.has_photo)
        _pending_match_actual_ids.pop(check.pending_id, None)
        _pending_match_cancellations.discard(check.pending_id)
        return True
    except Exception:
        logging.exception("Не удалось запустить Map Veto после подтверждения матча")
        if match_id is not None:
            await mapveto.discard(match_id)
        _pending_match_actual_ids.pop(check.pending_id, None)
        _pending_match_cancellations.discard(check.pending_id)
        await _requeue_ready_players(bot, check)
        return False


async def create_ready_check(bot: Bot, size: int, match) -> bool:
    team_a, team_b = match
    players = team_a + team_b
    pending_id = -int(time.time() * 1_000_000)
    while pending_id in ready_checks:
        pending_id -= 1
    check = ReadyCheck(pending_id, size, team_a, team_b, set(), time.time() + 30)
    for p in players:
        match_locks[p.user_id] = MatchLock(pending_id, p.chat_id, p.message_id, p.lang, p.has_photo)
    ready_checks[pending_id] = check
    try:
        await _save_ready_check(check)
        await _refresh_ready(check)
        check.task = asyncio.create_task(_ready_timeout(bot, check))
        return True
    except Exception:
        logging.exception("Не удалось сохранить подтверждение матча #%s", pending_id)
        await _claim_ready_check(check)
        await _remove_ready_check(check)
        await _requeue_ready_players(bot, check)
        return False


async def end_match(bot: Bot, match_id: int, text_key: str = "match_ended") -> None:
    """Завершает матч, удаляет сохранённое состояние и независимо разблокирует каждого игрока."""
    if match_id < 0:
        _pending_match_cancellations.add(match_id)
    # Берём игроков и из Veto, и из match_locks: это страхует от рассинхронизации
    # двух структур и гарантирует разблокировку каждого участника активного состава.
    actual_match_id = _pending_match_actual_ids.get(match_id, match_id)
    lobby_task = lobby_checkin_tasks.pop(actual_match_id, None)
    if lobby_task is not None and lobby_task is not asyncio.current_task():
        lobby_task.cancel()
    lobby_checkin_locks.pop(actual_match_id, None)
    ready = ready_checks.get(match_id)
    if ready is not None:
        participants_ready = {p.user_id for p in ready.players}
        if ready.task and ready.task is not asyncio.current_task():
            ready.task.cancel()
        ready_checks.pop(match_id, None)
        try:
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("DELETE FROM ready_checks WHERE pending_id=?", (match_id,))
                await db.commit()
        except Exception:
            logging.exception("Не удалось удалить ready-check #%s", match_id)
    else:
        participants_ready = set()
    veto = mapveto.vetos.get(actual_match_id)
    participants = {uid for uid, lock in list(match_locks.items()) if lock.match_id == match_id} | participants_ready
    if veto is not None:
        participants.update(p.user_id for p in veto.players)
    lock_by_user = {uid: lock for uid, lock in list(match_locks.items()) if lock.match_id == match_id}
    if veto is not None:
        for player in veto.players:
            lock_by_user.setdefault(
                player.user_id,
                MatchLock(match_id, player.chat_id, player.message_id, player.lang, player.has_photo),
            )
    # Снять все блокировки синхронно, до любых сетевых запросов.
    locks = [(uid, lock_by_user.get(uid)) for uid in participants]
    for uid in participants:
        match_locks.pop(uid, None)
    try:
        await mapveto.discard(actual_match_id)
        if actual_match_id != match_id:
            await mapveto.discard(match_id)
    except Exception:
        # Даже если SQLite временно недоступна, игроки должны получить разблокировку.
        logging.exception("Не удалось удалить сохранённое состояние матча #%s", actual_match_id)
    for uid, lock in locks:
        if lock is None:
            continue
        text = t(lock.lang, text_key)
        try:
            if lock.has_photo:
                await bot.edit_message_caption(
                    chat_id=lock.chat_id, message_id=lock.message_id,
                    caption=text, reply_markup=back_kb(lock.lang),
                )
            else:
                await bot.edit_message_text(text, chat_id=lock.chat_id, message_id=lock.message_id,
                                            reply_markup=back_kb(lock.lang))
            continue
        except Exception:
            logging.exception("Не удалось обновить экран игрока %s после матча #%s", uid, match_id)
        try:
            await bot.send_message(lock.chat_id, text, reply_markup=back_kb(lock.lang))
        except Exception:
            # Игрок мог заблокировать бота или удалить чат. Это не должно мешать разблокировке остальных.
            logging.warning("Не удалось отправить уведомление игроку %s после матча #%s", uid, match_id)



def _in_match(user_id: int) -> bool:
    return user_id in match_locks


def _resolved_match_id(lock: MatchLock | None) -> int | None:
    if lock is None:
        return None
    return _pending_match_actual_ids.get(lock.match_id, lock.match_id)


def _set_away(user_id: int, away: bool) -> None:
    lock = match_locks.get(user_id)
    v = mapveto.vetos.get(_resolved_match_id(lock)) if lock else None
    if v is not None:
        (v.away.add if away else v.away.discard)(user_id)


async def _return_to_match(message: Message, user_id: int) -> bool:
    """Из поддержки обратно на экран матча. False — матча уже нет (отменён/завершён), тогда идём в главное меню."""
    lock = match_locks.get(user_id)
    v = mapveto.vetos.get(_resolved_match_id(lock)) if lock else None
    p = next((q for q in v.players if q.user_id == user_id), None) if v else None
    if p is None:
        return False
    v.away.discard(user_id)
    if v.done and not v.duel and v.map:
        # Если карта уже выбрана, возвращаем игрока сразу к фото-карточке карты.
        await mapveto.show_player_screen(
            message.bot, v, p, replace_message_id=message.message_id, force_new=True,
        )
        await mapveto.persist(v)
        return True
    text, kb = mapveto.render(v, p)
    try:
        await message.edit_text(text, reply_markup=kb)
        p.message_id = lock.message_id = message.message_id
        p.has_photo = False
        lock.has_photo = False
        await mapveto.persist(v)
    except TelegramBadRequest:
        new = await message.answer(text, reply_markup=kb)
        p.message_id = lock.message_id = new.message_id
        p.has_photo = False
        lock.has_photo = False
        await mapveto.persist(v)
    return True


support.in_match = _in_match
support.set_away = _set_away
support.return_to_match = _return_to_match


def _sync_veto_message_id(user_id: int, message_id: int, has_photo: bool = False) -> None:
    lock = match_locks.get(user_id)
    if lock is not None:
        lock.message_id = int(message_id)
        lock.has_photo = bool(has_photo)


mapveto.on_message_replaced = _sync_veto_message_id


def modes_kb(lang: str = "ru") -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(text=name, callback_data=f"mode:{size}")
               for size, name in MODES.items()]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="play:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_kb(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t(lang, "cancel_search_b"), callback_data="search:cancel")]]
    )


def back_kb(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t(lang, "back"), callback_data="play:back")]]
    )


def search_text(size: int, s: Searcher) -> str:
    minutes, seconds = divmod(int(time.time() - s.started), 60)
    return t(s.lang, "search_text", mode=MODES[size], elo=s.elo, lvl=get_level(s.elo),
             n=len(queues[size]), time=f"{minutes}:{seconds:02d}")


MAX_UNITS = 24           # сохраняем как предпочтительное число ранних групп для диагностики
_MAX_CANDIDATES = 80     # наборы, сравниваемые по ELO; часть слотов резервируется для новых сочетаний


def build_units(searchers, size: int) -> list[list[Searcher]]:
    """Очередь -> неделимые единицы (одиночки/пати), без обрезания хвоста очереди.

    Раньше функция возвращала только первые 24 группы. Если они не складывались
    в полный матч, одиночки после этого лимита вообще никогда не рассматривались.
    """
    groups: dict[int, list[Searcher]] = {}
    for player in searchers:
        groups.setdefault(user_party.get(player.user_id, player.user_id), []).append(player)
    units: list[list[Searcher]] = []
    for group in groups.values():
        # В группу входят только участники пати, которые сами стоят в этой очереди.
        # Не разрываем группу автоматически, даже если она больше размера команды:
        # такой состав не попадёт в этот режим, пока лишние участники не выйдут из поиска.
        units.append(group)
    units.sort(key=lambda unit: min(player.started for player in unit))
    return units


def team_splits(units: list[list[Searcher]], size: int) -> list[tuple[float, int]]:
    """Все способы собрать одну команду по `size` игроков, не разрывая пати."""
    if not units or len(units) > 20:
        # В выбранный матч обычно входит не более 10 единиц. Защитный лимит
        # не позволяет случайно запустить экспоненциальный перебор огромного списка.
        return []
    sizes = [len(unit) for unit in units]
    elos = [sum(player.elo for player in unit) for unit in units]
    total = sum(elos)
    result = []
    for mask in range(1 << len(units)):
        n = sum_elo = 0
        for i in range(len(units)):
            if mask >> i & 1:
                n += sizes[i]
                sum_elo += elos[i]
        if n == size:
            result.append((abs(total - 2 * sum_elo) / size, mask))
    return result


def pick_units(units: list[list[Searcher]], need: int, size: int):
    """Ограниченный subset-sum по числу игроков; рассматривает всю очередь.

    Сохраняет ранние варианты для приоритета ожидания и детерминированно
    подмешивает варианты из хвоста, чтобы не игнорировать поздних игроков.
    """
    if need <= 0 or not units:
        return None
    # dp[сумма игроков] содержит индексы единиц. Переход идёт по убыванию,
    # поэтому каждая группа добавляется не более одного раза.
    dp: dict[int, list[tuple[int, ...]]] = {0: [()]}
    first_slots = max(1, _MAX_CANDIDATES * 3 // 4)
    sample_slots = max(0, _MAX_CANDIDATES - first_slots)
    seen_per_total: dict[int, int] = {0: 1}
    for idx, unit in enumerate(units):
        count = len(unit)
        if count <= 0 or count > need:
            continue
        for total in range(need, count - 1, -1):
            bases = dp.get(total - count)
            if not bases:
                continue
            bucket = dp.setdefault(total, [])
            for base in bases:
                candidate = base + (idx,)
                if len(bucket) < first_slots:
                    bucket.append(candidate)
                elif sample_slots:
                    seen = seen_per_total.get(total, 0)
                    # Простая детерминированная reservoir-схема. Она сохраняет
                    # первые старшие очереди, но добавляет разнообразные комбинации.
                    slot = (idx * 17 + seen * 13 + sum(base) * 7) % sample_slots
                    if seen % 3 == 0:
                        if len(bucket) < _MAX_CANDIDATES:
                            bucket.append(candidate)
                        else:
                            bucket[first_slots + slot] = candidate
                    seen_per_total[total] = seen + 1
    combinations = dp.get(need, [])
    if not combinations:
        return None
    best = None
    best_key = None
    for combo in combinations:
        chosen = [units[i] for i in combo]
        splits = team_splits(chosen, size)
        if not splits:
            continue
        diff = min(value for value, _ in splits)
        # При равном ELO приоритет набору с более ранним средним временем ожидания.
        wait_key = sum(min(p.started for p in unit) for unit in chosen) / len(chosen)
        key = (diff, wait_key)
        if best_key is None or key < best_key:
            best_key = key
            best = chosen
    return best

def balance_teams(units: list[list[Searcher]], size: int):
    """Две команды с максимально близким средним ELO. Если из-за пати и т.п. идеально не получается —
    остаётся лучшее из возможных разбиений. При равенстве выбирается случайное."""
    splits = team_splits(units, size)
    best = min(diff for diff, _ in splits)
    mask = random.choice([m for diff, m in splits if diff <= best + 1e-9])
    team_a = [p for i, u in enumerate(units) if mask >> i & 1 for p in u]
    team_b = [p for i, u in enumerate(units) if not mask >> i & 1 for p in u]
    random.shuffle(team_a)
    random.shuffle(team_b)
    return (team_a, team_b) if random.random() < 0.5 else (team_b, team_a)


def try_form_match(size: int):
    """Матч собирается, как только в очереди набралось нужное число игроков.
    Возвращает (команда 1, команда 2) или None. Вместе остаются только члены одной
    пати, которые сами находятся в этой очереди; не вошедшие в очередь не добавляются."""
    need = size * 2
    if len(queues[size]) < need:
        return None
    chosen = pick_units(build_units(queues[size].values(), size), need, size)
    if chosen is None:
        return None
    team_a, team_b = balance_teams(chosen, size)
    for p in team_a + team_b:
        queues[size].pop(p.user_id, None)
    return team_a, team_b


async def announce_match(bot: Bot, size: int, match) -> bool:
    """Сначала запускает подтверждение готовности; Map Veto стартует только после согласия всех."""
    return await create_ready_check(bot, size, match)


async def enforce_party_limits(bot: Bot) -> None:
    """Premium лидера закончился, а в пати больше игроков, чем разрешено без него, — случайный игрок
    (не лидер) автоматически выходит из пати."""
    for party in list(parties.values()):
        limit = await party_limit(party)
        while len(party.members) > limit:
            candidates = [m for m in party.members if m != party.leader_id]
            if not candidates:
                break
            uid = random.choice(candidates)
            nick = html.escape(await fetch_nickname(uid) or str(uid))
            remove_member(party, uid)
            await end_for_user(bot, uid, lambda L: t(L, "party_prem_ended_you"))
            await refresh_party(bot, party, note=lambda L: t(L, "party_prem_ended", nick=nick))


async def search_updater(bot: Bot) -> None:
    while True:
        await asyncio.sleep(SEARCH_REFRESH_SECONDS)
        try:
            await enforce_party_limits(bot)
        except Exception:
            logging.exception("Не удалось проверить ограничения пати")
        for size in MODES:
            # Сначала чистим очередь от удалённых/недоступных сообщений, и только потом
            # формируем матчи. Иначе stale-игрок мог попасть в матч до следующего refresh.
            if not await verify_queue_messages(bot, size):
                continue
            try:
                while (match := try_form_match(size)) is not None:
                    if not await announce_match(bot, size, match):
                        break
            except Exception:
                logging.exception("Ошибка формирования матчей для режима %s", MODES[size])



@router.callback_query(F.data == "menu:play")
async def play_menu(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    if await fetch_player(call.from_user.id) is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    if find_queue(call.from_user.id):
        await call.answer(t(lang, "already_searching"))
        return
    await call.message.edit_text(t(lang, "mode_select"), reply_markup=modes_kb(lang))
    await call.answer()


@router.callback_query(F.data.startswith("mode:"))
async def start_search(call: CallbackQuery):
    try:
        size = int(call.data.split(":")[1])
    except (ValueError, IndexError):
        await call.answer("Неизвестный режим", show_alert=True)
        return
    user_id = call.from_user.id
    lang = await i18n.get_lang(user_id)
    if size not in MODES:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    if await fetch_player(user_id) is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    if find_queue(user_id) is not None or user_id in match_locks:
        await call.answer(t(lang, "already_searching"), show_alert=True)
        return

    status = await admin.get_status(user_id)
    cooldown_until, _ = await features.get_match_cooldown(user_id)
    if status.get("banned") or status.get("muted"):
        await call.answer("❌ У тебя есть ограничение на поиск матчей.", show_alert=True)
        return
    if cooldown_until > int(time.time()):
        left = max(1, (cooldown_until - int(time.time()) + 59) // 60)
        await call.answer(f"⏳ Поиск будет доступен через {left} мин.", show_alert=True)
        return

    nickname, elo, played = await fetch_player(user_id)
    player = Searcher(
        user_id, nickname, elo, played, call.message.chat.id,
        call.message.message_id, time.time(), lang,
    )
    # В очередь добавляется только нажавший игрок. Другие участники его пати
    # присоединяются самостоятельно. build_units() удержит вместе только тех,
    # кто одновременно окажется в той же очереди и режиме.
    queues[size][user_id] = player
    try:
        await call.bot.edit_message_text(
            search_text(size, player), chat_id=player.chat_id,
            message_id=player.message_id, reply_markup=cancel_kb(lang),
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        drop_from_queues(user_id)
        await call.answer("❌ Не удалось открыть экран поиска. Нажми /start и попробуй снова.", show_alert=True)
        return
    except Exception:
        drop_from_queues(user_id)
        logging.exception("Не удалось запустить поиск игрока %s", user_id)
        await call.answer("Не удалось начать поиск. Попробуй ещё раз.", show_alert=True)
        return

    await call.answer()
    # Проверяем старые окна до формирования нового матча. Временная ошибка Telegram
    # не ломает очередь; подбор продолжится на следующем цикле search_updater.
    if await verify_queue_messages(call.bot, size):
        match = try_form_match(size)
        if match:
            await announce_match(call.bot, size, match)


@router.callback_query(F.data == "search:cancel")
async def cancel_search(call: CallbackQuery):
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    # Отмена затрагивает только самого нажавшего. Остальные участники его пати
    # продолжают поиск; если они уже в очереди, matchmaking сохранит их вместе.
    drop_from_queues(uid)
    try:
        await call.message.edit_text(t(lang, "search_cancelled"), reply_markup=back_kb(lang))
    except TelegramBadRequest:
        pass
    await call.answer()


@router.callback_query(F.data == "play:back")
async def play_back(call: CallbackQuery, state: FSMContext):
    await state.clear()
    nick = await fetch_nickname(call.from_user.id)
    lang = await i18n.get_lang(call.from_user.id)
    if nick is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    await call.message.edit_text(build_greeting(nick, new_user=False, lang=lang),
                                 reply_markup=main_menu(lang, call.from_user.id))
    await call.answer()


# ---------------------------------------------------------------- профиль

def season_display_number() -> int:
    return features.season_number_for_key(features.current_season_key())


MODE_LABELS = {0: "mode_all", **MODES}  # 0 = все режимы (для 0 — ключ i18n, остальные — как есть)


async def fetch_profile_data(user_id: int, bot: Bot | None = None) -> dict | None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            """SELECT nickname, game_id, created_at, elo, matches_played, balance, wins, kills, deaths, device, profile_theme,
                      (SELECT COUNT(*) FROM players p2
                        WHERE p2.created_at < p.created_at
                           OR (p2.created_at = p.created_at AND p2.user_id <= p.user_id)) AS uid
               FROM players p WHERE user_id = ?""",
            (user_id,),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        nickname, game_id, created_at, elo, played, balance, wins, kills, deaths, device, profile_theme, uid = row

        cur = await db.execute(
            "SELECT user_id,nickname,elo FROM players WHERE ban_until <= strftime('%s', 'now') ORDER BY elo DESC LIMIT 6"
        )
        top_rows = await cur.fetchall()
        cur = await db.execute("SELECT c.tag FROM clan_members cm JOIN clans c ON c.id=cm.clan_id WHERE cm.user_id=?", (user_id,))
        clan_row = await cur.fetchone()
        clan_tag = str(clan_row[0]) if clan_row else ""

        # статистика по матчам: раунды, последние результаты, карты
        cur = await db.execute(
            "SELECT COUNT(*), COALESCE(SUM(rounds_won + rounds_lost), 0) FROM matches WHERE user_id = ?",
            (user_id,),
        )
        matches_total, rounds = await cur.fetchone()
        cur = await db.execute(
            "SELECT won FROM matches WHERE user_id = ? ORDER BY played_at DESC, id DESC LIMIT 20",
            (user_id,),
        )
        recent = [bool(r[0]) for r in await cur.fetchall()]
        cur = await db.execute(
            "SELECT map, SUM(won), SUM(1 - won) FROM matches WHERE user_id = ? GROUP BY map",
            (user_id,),
        )
        maps = {}
        for map_key, wins, losses in await cur.fetchall():
            # Нормализуем ключи карт в названия, включая старые записи Zona 0.
            canonical_key = mapveto.canonical_map_key(map_key)
            canonical_name = mapveto.MAPS.get(canonical_key, (None, map_key))[1]
            old_w, old_l = maps.get(canonical_name, (0, 0))
            maps[canonical_name] = (old_w + int(wins), old_l + int(losses))

        cur = await db.execute(
            "SELECT COUNT(*) FROM players WHERE elo > ? AND ban_until <= strftime('%s', 'now')", (elo,))
        rank = (await cur.fetchone())[0] + 1

    top = []
    for top_uid, top_nick, top_elo in top_rows:
        top_avatar = None
        if bot is not None:
            try:
                top_avatar = await profile_images.get_image(int(top_uid), "avatar") or await fetch_avatar(bot, int(top_uid))
            except Exception:
                top_avatar = None
        top.append((top_nick, top_elo, top_avatar))
    premium_until = await get_premium_until(user_id)
    premium = premium_until > time.time()
    # плашки бан / мут / предупреждения (рисуются в шапке профиля рядом с ролью)
    status = await admin.get_status(user_id)
    badges = admin.profile_badges(status, await i18n.get_lang(user_id))
    achievement_badges = await features.get_profile_achievement_badges(user_id)
    # тема — привилегия Premium: без него рисуется тема по умолчанию (выбор при этом сохраняется)
    theme = profile_theme if premium and profile_theme in THEMES else DEFAULT_THEME
    return {
        "premium": premium, "premium_until": premium_until, "theme": theme,
        "nickname": nickname, "game_id": game_id, "uid": uid, "created_at": created_at,
        "elo": elo, "level": get_level(elo), "played": played,
        "device": device, "balance": balance, "wins": wins, "kills": kills,
        "deaths": deaths, "rank": None if status["banned"] else rank, "top": top, "season": season_display_number(), "clan_tag": clan_tag,
        "rounds": rounds, "matches_total": matches_total, "recent": recent, "maps": maps,
        # плашка роли в профиле: OWNER (создатель) главнее ADMIN; ADMIN — красная, OWNER — в цвет темы
        "role": "OWNER" if user_id == OWNER_ID else "ADMIN" if admin.is_admin(user_id) else "PLAYER",
        "badges": badges, "achievement_badges": achievement_badges,
    }


async def fetch_avatar(bot: Bot, user_id: int) -> bytes | None:
    """Аватарка из профиля Telegram (если есть и доступна)."""
    try:
        photos = await bot.get_user_profile_photos(user_id, limit=1)
        if not photos.photos:
            return None
        buf = io.BytesIO()
        await bot.download(photos.photos[0][-1], destination=buf)
        return buf.getvalue()
    except Exception:
        logging.exception("Не удалось получить аватарку")
        return None


def profile_kb(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t(lang, "hist_btn"), callback_data="hist:open")],
            [InlineKeyboardButton(text="📅 Сезон" if lang == "ru" else "📅 Season", callback_data="feat:season")],
            [InlineKeyboardButton(text=t(lang, "back"), callback_data="profile:back")],
        ]
    )


def history_kb(active: int, lang: str = "ru", page: int = 0, pages: int = 1,
               match_rows: list[tuple] | None = None) -> InlineKeyboardMarkup:
    filters = [InlineKeyboardButton(
        text=("✔️ " if key == active else "") + (t(lang, label) if key == 0 else label),
        callback_data=f"histp:{key}:0",
    ) for key, label in MODE_LABELS.items()]
    rows = [filters]
    for match_id, map_name, mode, won, rw, rl, k, d, a, elo, played_at, is_mvp in (match_rows or []):
        date_label = str(played_at or "")[:10]
        label = f"{'🏆' if won else '❌'} {MODES.get(mode, f'{mode}v{mode}')} · {map_name[:12]} · {rw}:{rl} · {date_label}"
        if is_mvp:
            label = "⭐ " + label
        rows.append([InlineKeyboardButton(text=label[:64], callback_data=f"histd:{match_id}:{active}:{page}")])
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=f"histp:{active}:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"histp:{active}:{page}"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=f"histp:{active}:{page + 1}"))
        rows.append(nav)
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="hist:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


HISTORY_LIMIT = 8


def _history_map_label(value: str) -> str:
    key = mapveto.canonical_map_key(value)
    if key in mapveto.MAPS:
        return mapveto.MAPS[key][1]
    return str(value or "Неизвестная карта")


async def history_page(user_id: int, mode: int = 0, page: int = 0):
    """Страница истории с быстрым открытием подробностей каждого матча."""
    page = max(0, int(page))
    async with aiosqlite.connect(DB_PATH) as db:
        query = "SELECT COUNT(*) FROM matches WHERE user_id=?"
        args: list = [user_id]
        if mode:
            query += " AND mode=?"
            args.append(mode)
        cur = await db.execute(query, args)
        total = int((await cur.fetchone())[0])
        pages = max(1, (total + HISTORY_LIMIT - 1) // HISTORY_LIMIT)
        page = min(page, pages - 1)
        query = (
            "SELECT id,map,mode,won,rounds_won,rounds_lost,kills,deaths,COALESCE(assists,0),"
            "elo_change,played_at,COALESCE(is_mvp,0) FROM matches WHERE user_id=?"
        )
        args = [user_id]
        if mode:
            query += " AND mode=?"
            args.append(mode)
        query += " ORDER BY played_at DESC,id DESC LIMIT ? OFFSET ?"
        args.extend([HISTORY_LIMIT, page * HISTORY_LIMIT])
        cur = await db.execute(query, args)
        raw_rows = await cur.fetchall()
    rows = []
    for match_id, map_key, m, won, rw, rl, k, d, a, elo, played_at, is_mvp in raw_rows:
        rows.append((int(match_id), _history_map_label(map_key), int(m), bool(won), int(rw), int(rl),
                     int(k or 0), int(d or 0), int(a or 0), int(elo or 0), str(played_at or ""), bool(is_mvp)))
    lang = await i18n.get_lang(user_id)
    head = "📜 <b>История матчей</b>" if lang == "ru" else "📜 <b>Match history</b>"
    lines = [head, f"Матчей: {total}" if lang == "ru" else f"Matches: {total}", ""]
    if not rows:
        lines.append("Матчей пока нет." if lang == "ru" else "No matches yet.")
    else:
        for match_id, mp, m, won, rw, rl, k, d, a, elo, played_at, is_mvp in rows:
            result = ("ПОБЕДА" if won else "ПОРАЖЕНИЕ") if lang == "ru" else ("WIN" if won else "LOSS")
            date_text = played_at[:16] if played_at else "—"
            mvp_mark = " · ⭐ MVP" if is_mvp else ""
            lines.append(
                f"{'🟢' if won else '🔴'} <b>#{match_id}</b> · {html.escape(mp)} · {MODES.get(m, f'{m}v{m}')} · {html.escape(date_text)}{mvp_mark}\n"
                f"{result} · {rw}:{rl} · K/D/A {k}/{d}/{a} · {elo:+d} ELO"
            )
    return "\n".join(lines), history_kb(mode, lang, page, pages, rows), page, pages


async def history_detail(user_id: int, match_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT id,map,mode,won,kills,deaths,COALESCE(assists,0) assists,rounds_won,rounds_lost,"
            "elo_change,played_at,finished_match_id,COALESCE(is_mvp,0) is_mvp "
            "FROM matches WHERE id=? AND user_id=?", (match_id, user_id)
        )
        match = await cur.fetchone()
        if not match:
            return None
        fm = None
        roster = []
        if match["finished_match_id"]:
            cur = await db.execute("SELECT * FROM finished_matches WHERE id=?", (match["finished_match_id"],))
            fm = await cur.fetchone()
            if fm:
                cur = await db.execute(
                    "SELECT user_id,nickname,team,kills,deaths,COALESCE(assists,0) assists "
                    "FROM finished_match_players WHERE fm_id=? ORDER BY team,kills DESC,nickname", (fm["id"],)
                )
                roster = await cur.fetchall()
    lang = await i18n.get_lang(user_id)
    win = bool(match["won"])
    label = ("Победа" if win else "Поражение") if lang == "ru" else ("Win" if win else "Loss")
    mode_label = MODES.get(int(match["mode"]), f"{match['mode']}v{match['mode']}")
    lines = [f"📋 <b>Матч #{match['id']}</b>",
             f"{html.escape(_history_map_label(match['map']))} · {mode_label}",
             f"Результат: <b>{label}</b>",
             f"Счёт: <b>{match['rounds_won']}:{match['rounds_lost']}</b>",
             f"K/D/A: <b>{match['kills']}/{match['deaths']}/{match['assists']}</b>",
             f"Изменение ELO: <b>{int(match['elo_change']):+d}</b>",
             f"Дата: {html.escape(str(match['played_at'] or '—'))}"]
    if match["is_mvp"]:
        lines.append("⭐ <b>Ты был MVP этого матча!</b>" if lang == "ru" else "⭐ <b>You were this match's MVP!</b>")
    photo_id = None
    if fm:
        if fm["mvp_user_id"] == user_id:
            lines.append("⭐ MVP матча: <b>ты</b>" if lang == "ru" else "⭐ Match MVP: <b>you</b>")
        elif fm["mvp_user_id"]:
            mvp_name = next((r["nickname"] for r in roster if int(r["user_id"]) == int(fm["mvp_user_id"])), str(fm["mvp_user_id"]))
            lines.append(f"⭐ MVP матча: <b>{html.escape(mvp_name)}</b>" if lang == "ru" else f"⭐ Match MVP: <b>{html.escape(mvp_name)}</b>")
        for team_no in (1, 2):
            members = [r for r in roster if int(r["team"]) == team_no]
            if members:
                lines.append("\n<b>Команда 1</b>" if team_no == 1 else "\n<b>Команда 2</b>")
                for r in members:
                    mark = "⭐ " if fm["mvp_user_id"] == r["user_id"] else ""
                    lines.append(f"{mark}{html.escape(r['nickname'])} · {r['kills'] or 0}/{r['deaths'] or 0}/{r['assists'] or 0}")
        if fm["photo_id"]:
            photo_id = str(fm["photo_id"])
    return "\n".join(lines), photo_id, int(match["mode"])


async def build_profile_image(bot: Bot, user_id: int, theme: str | None = None):
    """Рисует карточку профиля. theme — принудительная тема (для превью в настройках).
    Возвращает (jpeg, data) или None, если игрока нет."""
    data = await fetch_profile_data(user_id, bot=bot)
    if data is None:
        return None
    if theme in THEMES:
        data["theme"] = theme
    # своя аватарка (из настроек) главнее аватарки Telegram; свой баннер показывается только с Premium
    avatar = await profile_images.get_image(user_id, "avatar") or await fetch_avatar(bot, user_id)
    banner = None
    if data["premium"]:
        stored = await profile_images.get_banner(user_id)
        if stored:  # исходник обрезается под шапку по сохранённому положению и масштабу
            try:
                banner = await asyncio.to_thread(profile_images.crop_banner, *stored)
            except Exception:
                logging.exception("Не удалось обрезать баннер")
    image = await asyncio.to_thread(render_profile, data, avatar, banner)
    return image, data


async def send_profile(bot: Bot, chat_id: int, user_id: int) -> bool:
    result = await build_profile_image(bot, user_id)
    if result is None:
        return False
    image, data = result
    lang = await i18n.get_lang(user_id)
    caption = t(lang, "profile_caption", season=season_display_number())
    if data["premium"]:
        caption += t(lang, "prem_until_line", date=fmt_date(data["premium_until"]))
    await bot.send_photo(
        chat_id,
        BufferedInputFile(image, filename="profile.jpg"),
        caption=caption,
        reply_markup=profile_kb(lang),
    )
    return True


async def safe_delete(message: Message) -> None:
    try:
        await message.delete()
    except TelegramBadRequest:
        pass


@router.callback_query(F.data == "menu:profile")
async def open_profile(call: CallbackQuery):
    await call.answer()
    if not await send_profile(call.bot, call.message.chat.id, call.from_user.id):
        await call.message.answer(t(await i18n.get_lang(call.from_user.id), "start_first"))
        return
    await safe_delete(call.message)


@router.callback_query(F.data == "feat:profile_back")
async def features_profile_back(call: CallbackQuery):
    await call.answer()
    if await send_profile(call.bot, call.message.chat.id, call.from_user.id):
        await safe_delete(call.message)


@router.callback_query(F.data == "profile:back")
async def profile_back(call: CallbackQuery):
    nick = await fetch_nickname(call.from_user.id)
    lang = await i18n.get_lang(call.from_user.id)
    if nick is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    await call.answer()
    await call.message.answer(build_greeting(nick, new_user=False, lang=lang),
                              reply_markup=main_menu(lang, call.from_user.id))
    await safe_delete(call.message)


@router.callback_query(F.data == "hist:open")
async def history_open(call: CallbackQuery):
    text, kb, _, _ = await history_page(call.from_user.id, 0, 0)
    await call.message.answer(text, reply_markup=kb)
    await safe_delete(call.message)
    await call.answer()


@router.callback_query(F.data == "hist:back")
async def history_back(call: CallbackQuery):
    await call.answer()
    if await send_profile(call.bot, call.message.chat.id, call.from_user.id):
        await safe_delete(call.message)


@router.callback_query(F.data.regexp(r"^histp:(0|1|2|4|5):\d+$"))
async def history_page_open(call: CallbackQuery):
    _, raw_mode, raw_page = call.data.split(":")
    mode, page = int(raw_mode), int(raw_page)
    text, kb, _, _ = await history_page(call.from_user.id, mode, page)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest as exc:
        if "not modified" not in str(exc).lower():
            await call.message.answer(text, reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.regexp(r"^histd:\d+:(0|1|2|4|5):\d+$"))
async def history_detail_open(call: CallbackQuery):
    _, raw_id, raw_mode, raw_page = call.data.split(":")
    detail = await history_detail(call.from_user.id, int(raw_id))
    if not detail:
        await call.answer("Матч в истории не найден.", show_alert=True)
        return
    text, photo_id, _ = detail
    back = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ К истории", callback_data=f"histp:{raw_mode}:{raw_page}")
    ]])
    if photo_id:
        try:
            await call.message.answer_photo(photo_id, caption=f"📸 Скриншот матча #{raw_id}")
        except TelegramAPIError:
            try:
                await call.message.answer_document(photo_id, caption=f"📸 Скриншот матча #{raw_id}")
            except TelegramAPIError:
                text += "\n\n⚠️ Скриншот больше недоступен в Telegram."
    await call.message.answer(text, reply_markup=back)
    await safe_delete(call.message)
    await call.answer()


@router.callback_query(F.data.regexp(r"^hist:(0|1|2|4|5)$"))
async def history_filter_legacy(call: CallbackQuery):
    mode = int(call.data.split(":")[1])
    text, kb, _, _ = await history_page(call.from_user.id, mode, 0)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        await call.message.answer(text, reply_markup=kb)
    await call.answer()


# ---------------------------------------------------------------- рейтинг

RATING_SIZE = 10
RATING_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


async def fetch_top(limit: int = RATING_SIZE) -> list[tuple[str, int]]:
    """Топ игроков по ELO : [(nickname, elo), ...]."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT nickname, elo FROM players WHERE ban_until <= strftime('%s', 'now') "
            "ORDER BY elo DESC, created_at ASC, user_id ASC LIMIT ?",
            (limit,),
        )
        return [(n, e) for n, e in await cur.fetchall()]


async def rating_text(lang: str = "ru") -> str:
    top = await fetch_top()
    lines = [t(lang, "rating_title", n=RATING_SIZE), ""]
    if not top:
        lines.append(t(lang, "rating_empty"))
    else:
        for i, (nick, elo) in enumerate(top, start=1):
            place = RATING_MEDALS.get(i, f"{i}.")
            lines.append(
                f"{place} <b>{html.escape(nick)}</b>\n"
                + t(lang, "rating_line", lvl=get_level(elo), elo=elo)
            )
    return "\n".join(lines)


@router.callback_query(F.data == "menu:rating")
async def open_rating(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    if await fetch_player(call.from_user.id) is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    await call.message.edit_text(await rating_text(lang), reply_markup=back_kb(lang))
    await call.answer()


# ---------------------------------------------------------------- пати

PARTY_MAX_FREE = 2      # максимум игроков в пати
PARTY_MAX_PREMIUM = 3   # ... если у лидера активен Premium


async def party_limit(party: "Party") -> int:
    return PARTY_MAX_PREMIUM if await shop.is_premium(party.leader_id) else PARTY_MAX_FREE


@dataclass
class Party:
    leader_id: int
    members: list[int]  # лидер всегда первый


parties: dict[int, Party] = {}                # leader_id -> Party
user_party: dict[int, int] = {}               # user_id -> leader_id
party_msgs: dict[int, tuple[int, int]] = {}   # user_id -> (chat_id, message_id) окна пати
party_invites: set[tuple[int, int]] = set()   # (leader_id, приглашённый user_id)


class PartyFind(StatesGroup):
    game_id = State()


def get_party(user_id: int) -> Party | None:
    leader_id = user_party.get(user_id)
    return parties.get(leader_id) if leader_id is not None else None


def create_party(user_id: int) -> Party:
    party = Party(leader_id=user_id, members=[user_id])
    parties[user_id] = party
    user_party[user_id] = user_id
    return party


def remove_member(party: Party, user_id: int) -> None:
    if user_id in party.members:
        party.members.remove(user_id)
    user_party.pop(user_id, None)


def drop_party(party: Party) -> None:
    for uid in party.members:
        user_party.pop(uid, None)
    parties.pop(party.leader_id, None)
    for inv in [i for i in party_invites if i[0] == party.leader_id]:
        party_invites.discard(inv)


async def fetch_member_stats(user_id: int):
    """(nickname, elo, matches_played, kills, deaths) или None."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT nickname, elo, matches_played, kills, deaths FROM players WHERE user_id = ?",
            (user_id,),
        )
        return await cur.fetchone()


async def fetch_by_game_id(game_id: str):
    """(user_id, nickname) по игровому ID или None."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id, nickname FROM players WHERE game_id = ?", (game_id,))
        return await cur.fetchone()


async def party_text(party: Party, note: str | None = None, lang: str = "ru") -> str:
    lines = [t(lang, "party_title", n=len(party.members), max=await party_limit(party)), ""]
    for uid in party.members:
        row = await fetch_member_stats(uid)
        if row is None:
            continue
        nick, elo, played, kills, deaths = row
        kd = kills / deaths if deaths else float(kills)
        rating = t(lang, "party_rating", elo=elo, lvl=get_level(elo))
        crown = "👑" if uid == party.leader_id else "👤"
        lines.append(f"<blockquote>{crown} <b>{html.escape(nick)}</b>\n{rating} · K/D {kd:.2f}</blockquote>")
    if note:
        lines += ["", note]
    return "\n".join(lines)


def party_kb(party: Party, user_id: int, lang: str = "ru") -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if user_id == party.leader_id:
        rows.append([InlineKeyboardButton(text=t(lang, "party_find_b"), callback_data="party:find")])
        rows.append([
            InlineKeyboardButton(text=t(lang, "party_kick_b"), callback_data="party:kick"),
            InlineKeyboardButton(text=t(lang, "party_disband_b"), callback_data="party:disband"),
        ])
    else:
        rows.append([InlineKeyboardButton(text=t(lang, "party_leave_b"), callback_data="party:leave")])
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="party:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def party_empty_kb(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=t(lang, "party_create_b"), callback_data="party:create")],
            [InlineKeyboardButton(text=t(lang, "back"), callback_data="party:back")],
        ]
    )


def find_cancel_kb(lang: str = "ru") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t(lang, "back"), callback_data="party:show")]]
    )


async def notify(bot: Bot, user_id: int, text, kb: InlineKeyboardMarkup | None = None) -> None:
    """Без кнопок — временное уведомление (пропадает через 5 секунд, ничего не заменяет).
    С кнопками — обычное сообщение-окно. text — строка или функция lang -> строка (язык получателя)."""
    if callable(text):
        text = text(await i18n.get_lang(user_id))
    if kb is None:
        await cleanup.send_temp(bot, user_id, text)
        return
    try:
        await bot.send_message(user_id, text, reply_markup=kb)
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


async def show_party(bot: Bot, user_id: int, chat_id: int, message_id: int, note: str | None = None) -> bool:
    """Рисует окно пати в указанном сообщении и запоминает его для обновлений."""
    party = get_party(user_id)
    if party is None:
        return False
    party_msgs[user_id] = (chat_id, message_id)
    lang = await i18n.get_lang(user_id)
    try:
        await bot.edit_message_text(
            await party_text(party, note, lang),
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=party_kb(party, user_id, lang),
        )
    except TelegramBadRequest:
        pass  # то же содержимое / сообщение удалено
    return True


async def refresh_party(bot: Bot, party: Party, note=None, skip: int | None = None) -> None:
    """Обновляет окно пати у всех участников, у кого оно открыто.
    note — готовый текст или функция lang -> текст (чтобы каждый видел заметку на своём языке)."""
    for uid in list(party.members):
        if uid == skip:
            continue
        msg = party_msgs.get(uid)
        if msg and uid not in match_locks:
            text = note(await i18n.get_lang(uid)) if callable(note) else note
            await show_party(bot, uid, msg[0], msg[1], text)


async def end_for_user(bot: Bot, user_id: int, text) -> None:
    """Сообщает игроку, что пати для него закончилась (в его окне пати или новым сообщением)."""
    lang = await i18n.get_lang(user_id)
    text = text(lang) if callable(text) else text
    msg = party_msgs.pop(user_id, None)
    if user_id in match_locks:      # игрок в матче: его экран не заменяем
        await cleanup.send_temp(bot, user_id, text)
        return
    if msg:
        try:
            await bot.edit_message_text(text, chat_id=msg[0], message_id=msg[1], reply_markup=back_kb(lang))
            return
        except TelegramBadRequest:
            pass
    await notify(bot, user_id, text, back_kb(lang))


async def party_open(message: Message, user_id: int, bot: Bot) -> None:
    party = get_party(user_id)
    if party:
        await show_party(bot, user_id, message.chat.id, message.message_id)
        return
    lang = await i18n.get_lang(user_id)
    await message.edit_text(t(lang, "party_empty"), reply_markup=party_empty_kb(lang))


@router.callback_query(F.data == "menu:party")
async def party_menu(call: CallbackQuery, state: FSMContext):
    if await fetch_player(call.from_user.id) is None:
        await call.answer(t(await i18n.get_lang(call.from_user.id), "start_first"), show_alert=True)
        return
    await state.clear()
    await party_open(call.message, call.from_user.id, call.bot)
    await call.answer()


@router.callback_query(F.data == "party:show")
async def party_show(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await party_open(call.message, call.from_user.id, call.bot)
    await call.answer()


@router.callback_query(F.data == "party:create")
async def party_create(call: CallbackQuery):
    uid = call.from_user.id
    if await fetch_player(uid) is None:
        await call.answer(t(await i18n.get_lang(uid), "start_first"), show_alert=True)
        return
    if get_party(uid) is None:
        drop_from_queues(uid)
        create_party(uid)
    await show_party(call.bot, uid, call.message.chat.id, call.message.message_id)
    await call.answer()


@router.callback_query(F.data == "party:back")
async def party_back(call: CallbackQuery, state: FSMContext):
    await state.clear()
    party_msgs.pop(call.from_user.id, None)
    nick = await fetch_nickname(call.from_user.id)
    lang = await i18n.get_lang(call.from_user.id)
    if nick is None:
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    await call.message.edit_text(build_greeting(nick, new_user=False, lang=lang),
                                 reply_markup=main_menu(lang, call.from_user.id))
    await call.answer()


# ---- найти игрока / приглашение

@router.callback_query(F.data == "party:find")
async def party_find(call: CallbackQuery, state: FSMContext):
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    party = get_party(uid)
    if party is None or party.leader_id != uid:
        await call.answer(t(lang, "party_only_leader_invite"), show_alert=True)
        return
    if len(party.members) >= await party_limit(party):
        await call.answer(t(lang, "party_full_alert"), show_alert=True)
        return
    await state.set_state(PartyFind.game_id)
    await state.update_data(chat_id=call.message.chat.id, msg_id=call.message.message_id)
    party_msgs[uid] = (call.message.chat.id, call.message.message_id)
    await call.message.edit_text(t(lang, "party_find_prompt"), reply_markup=find_cancel_kb(lang))
    await call.answer()


@router.message(PartyFind.game_id, F.text)
async def party_find_input(message: Message, state: FSMContext):
    uid = message.from_user.id
    bot = message.bot
    lang = await i18n.get_lang(uid)
    data = await state.get_data()
    chat_id, msg_id = data["chat_id"], data["msg_id"]
    await safe_delete(message)

    party = get_party(uid)
    if party is None or party.leader_id != uid:
        await state.clear()
        await notify(bot, uid, t(lang, "party_not_leader"), back_kb(lang))
        return

    async def fail(key: str):
        try:
            await bot.edit_message_text(
                t(lang, "party_find_fail", text=t(lang, key)),
                chat_id=chat_id, message_id=msg_id, reply_markup=find_cancel_kb(lang),
            )
        except TelegramBadRequest:
            pass

    game_id = message.text.strip()
    if not is_valid_game_id(game_id):
        await fail("pf_digits")
        return
    if len(party.members) >= await party_limit(party):
        await fail("pf_full")
        return
    target = await fetch_by_game_id(game_id)
    if target is None:
        await fail("pf_notfound")
        return
    target_id, target_nick = target
    if target_id == uid:
        await fail("pf_self")
        return
    if target_id in match_locks:
        await fail("pf_inmatch")
        return
    if get_party(target_id):
        await fail("pf_inparty")
        return
    if (uid, target_id) in party_invites:
        await fail("pf_invited")
        return

    leader_nick = await fetch_nickname(uid) or t(lang, "party_default_nick")
    tlang = await i18n.get_lang(target_id)   # приглашение приходит на языке приглашённого
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[
            InlineKeyboardButton(text=t(tlang, "invite_accept_b"), callback_data=f"pinv:acc:{uid}"),
            InlineKeyboardButton(text=t(tlang, "invite_decline_b"), callback_data=f"pinv:dec:{uid}"),
        ]]
    )
    try:
        await bot.send_message(
            target_id,
            t(tlang, "invite_text", nick=html.escape(leader_nick)),
            reply_markup=kb,
        )
    except (TelegramBadRequest, TelegramForbiddenError):
        await fail("pf_blocked")
        return

    party_invites.add((uid, target_id))
    await state.clear()
    await show_party(
        bot, uid, chat_id, msg_id,
        note=t(lang, "invite_sent", nick=html.escape(target_nick)),
    )


@router.message(PartyFind.game_id)
async def party_find_not_text(message: Message):
    await cleanup.temp_reply(message, t(await i18n.get_lang(message.from_user.id), "send_id_text"))


@router.callback_query(F.data.regexp(r"^pinv:(acc|dec):\d+$"))
async def party_invite_answer(call: CallbackQuery):
    _, action, leader_raw = call.data.split(":")
    leader_id, uid = int(leader_raw), call.from_user.id
    bot = call.bot
    key = (leader_id, uid)
    lang = await i18n.get_lang(uid)

    if key not in party_invites:
        await call.answer(t(lang, "invite_expired"), show_alert=True)
        try:
            await call.message.edit_text(t(lang, "invite_expired_dot"), reply_markup=back_kb(lang))
        except TelegramBadRequest:
            pass
        return
    party_invites.discard(key)

    nick = await fetch_nickname(uid) or call.from_user.full_name
    nick_h = html.escape(nick)

    if action == "dec":
        await call.message.edit_text(t(lang, "you_declined"), reply_markup=back_kb(lang))
        await call.answer()
        await notify(bot, leader_id, lambda L: t(L, "they_declined", nick=nick_h))
        return

    party = parties.get(leader_id)
    if party is None:
        await call.message.edit_text(t(lang, "party_disbanded_already"), reply_markup=back_kb(lang))
        await call.answer()
        return
    if get_party(uid):
        await call.message.edit_text(t(lang, "in_other_party"), reply_markup=back_kb(lang))
        await call.answer()
        return
    if len(party.members) >= await party_limit(party):
        await call.message.edit_text(t(lang, "party_no_slots"), reply_markup=back_kb(lang))
        await call.answer()
        await notify(bot, leader_id, lambda L: t(L, "they_cant_join", nick=nick_h))
        return

    drop_from_queues(uid)
    party.members.append(uid)
    user_party[uid] = leader_id
    await call.answer(t(lang, "you_in_party"))
    await show_party(bot, uid, call.message.chat.id, call.message.message_id)
    await notify(bot, leader_id, lambda L: t(L, "they_joined", nick=nick_h))
    await refresh_party(bot, party, skip=uid)


# ---- исключить / распустить / выйти

@router.callback_query(F.data == "party:kick")
async def party_kick_menu(call: CallbackQuery):
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    party = get_party(uid)
    if party is None or party.leader_id != uid:
        await call.answer(t(lang, "only_leader"), show_alert=True)
        return
    others = [m for m in party.members if m != uid]
    if not others:
        await call.answer(t(lang, "nobody_to_kick"), show_alert=True)
        return
    rows = []
    for m in others:
        nick = await fetch_nickname(m) or str(m)
        rows.append([InlineKeyboardButton(text=f"🚫 {nick}", callback_data=f"party:kk:{m}")])
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="party:show")])
    await call.message.edit_text(
        t(lang, "kick_title"),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows),
    )
    await call.answer()


@router.callback_query(F.data.regexp(r"^party:kk:\d+$"))
async def party_kick(call: CallbackQuery):
    uid = call.from_user.id
    victim = int(call.data.split(":")[2])
    lang = await i18n.get_lang(uid)
    party = get_party(uid)
    if party is None or party.leader_id != uid:
        await call.answer(t(lang, "only_leader"), show_alert=True)
        return
    if victim == uid or victim not in party.members:
        await call.answer(t(lang, "not_in_party_anymore"), show_alert=True)
        await show_party(call.bot, uid, call.message.chat.id, call.message.message_id)
        return
    nick = html.escape(await fetch_nickname(victim) or str(victim))
    remove_member(party, victim)
    await end_for_user(call.bot, victim, lambda L: t(L, "you_kicked"))
    await show_party(
        call.bot, uid, call.message.chat.id, call.message.message_id,
        note=t(lang, "player_kicked", nick=nick),
    )
    await refresh_party(call.bot, party, skip=uid)
    await call.answer()


@router.callback_query(F.data == "party:disband")
async def party_disband(call: CallbackQuery):
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    party = get_party(uid)
    if party is None or party.leader_id != uid:
        await call.answer(t(lang, "only_leader"), show_alert=True)
        return
    others = [m for m in party.members if m != uid]
    drop_party(party)
    party_msgs.pop(uid, None)
    for m in others:
        await end_for_user(call.bot, m, lambda L: t(L, "party_disbanded"))
    await call.message.edit_text(t(lang, "party_disbanded"), reply_markup=back_kb(lang))
    await call.answer()


@router.callback_query(F.data == "party:leave")
async def party_leave(call: CallbackQuery):
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    party = get_party(uid)
    if party is None:
        await call.answer(t(lang, "not_in_party"), show_alert=True)
        await call.message.edit_text(t(lang, "not_in_party_dot"), reply_markup=back_kb(lang))
        return
    if party.leader_id == uid:
        await call.answer(t(lang, "leader_only_disband"), show_alert=True)
        return
    nick = html.escape(await fetch_nickname(uid) or str(uid))
    remove_member(party, uid)
    party_msgs.pop(uid, None)
    await call.message.edit_text(t(lang, "you_left"), reply_markup=back_kb(lang))
    await call.answer()
    await refresh_party(call.bot, party, note=lambda L: t(L, "player_left", nick=nick))


@router.callback_query(F.data.startswith("party:"))
async def party_stale(call: CallbackQuery):
    """Нажатие на кнопку пати, которой уже нет (например, после перезапуска бота)."""
    await call.answer(t(await i18n.get_lang(call.from_user.id), "stale"), show_alert=True)


@router.callback_query(F.data == "menu:rules")
async def open_rules(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    await call.message.edit_text(t(lang, "rules"), reply_markup=back_kb(lang))
    await call.answer()


@router.callback_query(F.data.startswith("menu:"))
async def menu_stub(call: CallbackQuery):
    await call.answer(t(await i18n.get_lang(call.from_user.id), "soon"), show_alert=False)


@router.message(Reg.device)
async def device_buttons_only(message: Message):
    await cleanup.temp_reply(message, t(guess_lang(message.from_user), "pick_device_btn"))


@router.message(Reg.nickname)
@router.message(Reg.game_id)
async def only_text(message: Message):
    await cleanup.temp_reply(message, t(guess_lang(message.from_user), "text_only"))


@router.message(Command("endmatch", "off"), F.from_user.id.func(admin.is_admin))
async def endmatch_cmd(message: Message):
    """/off (то же, что /endmatch) — завершить матч, в котором ты сейчас; /off <user_id> — матч этого игрока; /off all — все матчи."""
    parts = (message.text or "").split()
    arg = parts[1] if len(parts) > 1 else None
    if arg == "all":
        ids = {lock.match_id for lock in match_locks.values()}
    elif arg is None or arg.isdigit():
        lock = match_locks.get(int(arg) if arg else message.from_user.id)
        ids = {lock.match_id} if lock else set()
    else:
        await cleanup.temp_reply(message, "Использование: /off [user_id | all]")
        return
    if not ids:
        await cleanup.temp_reply(message, "Ты сейчас не в матче." if arg is None else "Активных матчей нет.")
        return
    for match_id in ids:
        await end_match(message.bot, match_id)
    await cleanup.temp_reply(message, f"✅ Завершено матчей: {len(ids)}")


async def remove_from_play(bot: Bot, user_id: int) -> None:
    """Бан: удаляет игрока из поиска/матча и из пати. Матч с неполным составом отменяется."""
    drop_from_queues(user_id)
    lock = match_locks.get(user_id)
    if lock is not None:
        match_id = lock.match_id
        if match_id >= 0:
            try:
                await mapveto.drop_player(user_id)
            except Exception:
                logging.exception("Не удалось удалить забаненного игрока %s из состава матча #%s", user_id, match_id)
        # Отменяем матч целиком: при pending ID Veto ещё может создаваться, а в
        # активном матче состав уже нельзя безопасно засчитать без замены.
        await end_match(bot, match_id, "match_cancelled_player_removed")
    party = get_party(user_id)
    if party is None:
        return
    if party.leader_id == user_id:
        others = [m for m in party.members if m != user_id]
        drop_party(party)
        party_msgs.pop(user_id, None)
        for m in others:
            await end_for_user(bot, m, lambda L: t(L, "party_disbanded"))
    else:
        nick = html.escape(await fetch_nickname(user_id) or str(user_id))
        remove_member(party, user_id)
        party_msgs.pop(user_id, None)
        await refresh_party(bot, party, note=lambda L: t(L, "player_left", nick=nick))



async def restore_active_matches(bot: Bot) -> None:
    """Восстанавливает активные матчи и блокировки игроков после перезапуска бота."""
    restored = await mapveto.restore_active_matches(Searcher)
    for veto in restored:
        if veto.reserved:
            size = next((mode_size for mode_size, mode_name in MODES.items() if mode_name == veto.mode), None)
            if size is None:
                await mapveto.discard(veto.match_id)
                continue
            for player in veto.players:
                # За время остановки процесса игрок мог получить бан/мут. Не возвращаем
                # такого участника в очередь из старого резервного снимка матча.
                try:
                    status = await admin.get_status(player.user_id)
                except Exception:
                    logging.exception("Не удалось проверить ограничения игрока %s при возврате в поиск", player.user_id)
                    continue
                if status.get("banned") or status.get("muted"):
                    continue
                queues[size][player.user_id] = player
                try:
                    await bot.edit_message_text(
                        search_text(size, player), chat_id=player.chat_id, message_id=player.message_id,
                        reply_markup=cancel_kb(player.lang),
                    )
                except (TelegramBadRequest, TelegramForbiddenError):
                    drop_from_queues(player.user_id)
                except Exception:
                    logging.exception("Не удалось вернуть игрока %s в поиск после незавершённого запуска", player.user_id)
                    drop_from_queues(player.user_id)
            await mapveto.discard(veto.match_id)
            continue
        # Сначала восстанавливаем блокировки, чтобы отмена матча из-за найденного бана
        # могла обновить экраны всех ранее участвовавших игроков.
        for player in veto.players:
            match_locks[player.user_id] = MatchLock(
                veto.match_id, player.chat_id, player.message_id, player.lang, player.has_photo
            )
        if veto.invalid_roster:
            await end_match(bot, veto.match_id, "match_cancelled_player_removed")
            continue
        # Если бан был записан в БД перед аварийным завершением процесса, не возвращаем
        # забаненного игрока в активный матч после перезапуска.
        banned = []
        for player in veto.players:
            try:
                status = await admin.get_status(player.user_id)
                if status.get("banned"):
                    banned.append(player.user_id)
            except Exception:
                logging.exception("Не удалось проверить статус игрока %s при восстановлении", player.user_id)
        if banned:
            for uid in banned:
                try:
                    await mapveto.drop_player(uid)
                except Exception:
                    logging.exception("Не удалось удалить забаненного игрока %s из восстановленного матча", uid)
            await end_match(bot, veto.match_id, "match_cancelled_player_removed")
            continue
        try:
            await mapveto.refresh(bot, veto)
            await mapveto.persist(veto)  # сохраняем новые message_id, если восстановленный матч уже с выбранной картой
            if not veto.done:
                mapveto.resume_timer(bot, veto)
        except Exception:
            logging.exception("Не удалось восстановить интерфейс матча #%s", veto.match_id)
            await end_match(bot, veto.match_id, "match_cancelled_admin")
    if restored:
        logging.info("Восстановлено активных матчей: %s", len(restored))


async def restore_ready_checks(bot: Bot) -> None:
    """Восстанавливает подтверждения найденных матчей после перезапуска бота."""
    now = time.time()
    async with aiosqlite.connect(DB_PATH) as db:
        rows = await (await db.execute(
            "SELECT pending_id,mode_size,team_a_json,team_b_json,accepted_json,expires_at "
            "FROM ready_checks ORDER BY created_at"
        )).fetchall()
    restored = 0
    for row in rows:
        pending_id, size, team_a_raw, team_b_raw, accepted_raw, expires_at = row
        try:
            team_a = [Searcher(**item) for item in json.loads(team_a_raw)]
            team_b = [Searcher(**item) for item in json.loads(team_b_raw)]
            accepted = {int(uid) for uid in json.loads(accepted_raw)}
            players = team_a + team_b
            if not players or size not in MODES or len(accepted - {p.user_id for p in players}):
                raise ValueError("Некорректный ready-check payload")
            check = ReadyCheck(int(pending_id), int(size), team_a, team_b, accepted, float(expires_at))
            ready_checks[check.pending_id] = check
            for player in players:
                match_locks[player.user_id] = MatchLock(check.pending_id, player.chat_id, player.message_id, player.lang, player.has_photo)
            check.task = asyncio.create_task(_ready_timeout(bot, check))
            restored += 1
        except Exception:
            logging.exception("Не удалось восстановить ready-check #%s; удаляю повреждённую запись", pending_id)
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("DELETE FROM ready_checks WHERE pending_id=?", (pending_id,))
                await db.commit()
    if restored:
        logging.info("Восстановлено подтверждений готовности: %s", restored)


async def main():
    if not TOKEN:
        raise SystemExit("Не найден BOT_TOKEN. Создай файл .env (см. .env.example)")
    logging.basicConfig(level=logging.INFO)
    await init_db()
    await i18n.init_lang_db()
    await shop.init_shop_db()
    await mapveto.init_db()
    await results.init_results_db()
    await features.init_db()
    await clans.init_db()
    # Tournament feature temporarily disabled; module and DB code are preserved.
    await admin.init_admin_db()
    await profile_images.init_images_db()
    await support.init_support_db()
    proxy = os.getenv("PROXY_URL")  # необязательно, нужен если Telegram заблокирован
    session = AiohttpSession(proxy=proxy) if proxy else None
    bot = Bot(TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    global bot_instance
    bot_instance = bot
    await configure_bot_commands(bot)
    await features.ensure_current_season(bot)
    # Tournament recovery is paused while tournaments are hidden.
    dp = Dispatcher(storage=MemoryStorage())
    # автоочистка чата: остаётся только последнее сообщение игрока и последнее сообщение бота
    bot.session.middleware(cleanup.CleanupRequestMiddleware())
    dp.message.outer_middleware(cleanup.UserMessageCleanup())
    dp.callback_query.outer_middleware(cleanup.CallbackSeed())
    # баны и муты: запрещённые кнопки и ввод блокируются
    dp.message.outer_middleware(admin.RestrictionMiddleware())
    dp.callback_query.outer_middleware(admin.RestrictionMiddleware())
    # игрок в найденном матче не может выйти: блокируются /start, кнопки и любые сообщения
    dp.message.outer_middleware(MatchLockMiddleware())
    dp.callback_query.outer_middleware(MatchLockMiddleware())
    admin.remove_from_play = remove_from_play
    admin.remove_from_queue = drop_from_queues
    mapveto.on_cancel = end_match     # отмена матча голосованием игроков
    mapveto.on_map_ready = None  # подтверждение «Я в лобби» отключено по запросу владельца
    results.end_match = end_match     # матч завершается, когда хост прислал скриншот итогов
    admin.cancel_match = lambda bot, match_id: end_match(bot, match_id, "match_cancelled_admin")   # отмена из админ-панели
    admin.log_active_match_cancel = results.log_active_match_cancel
    admin.open_main_menu = show_main_menu
    await restore_active_matches(bot)
    await restore_ready_checks(bot)
    # Tournament match timers are paused temporarily.
    # магазин, поддержка и настройки — раньше основного роутера, иначе их кнопки перехватит заглушка menu:*
    dp.include_router(admin.router)   # /admin — самым первым
    dp.include_router(results.admin_router)   # завершённые матчи (проверка итогов админом)
    dp.include_router(shop.router)
    dp.include_router(support.router)
    dp.include_router(features.router)
    dp.include_router(clans.router)
    # Tournament router intentionally not registered during temporary suspension.
    settings.build_profile_image = build_profile_image
    search.build_profile_image = build_profile_image  # функция определена ниже по файлу, поэтому подставляем здесь
    clans.build_profile_image = build_profile_image
    dp.include_router(settings.router)
    dp.include_router(search.router)   # раньше основного роутера: иначе menu:search перехватит заглушка menu:*
    dp.include_router(mapveto.router)
    dp.include_router(results.router)   # скриншот итогов от хоста
    dp.include_router(router)
    updater = asyncio.create_task(search_updater(bot))
    async def season_rotation_loop():
        while True:
            await asyncio.sleep(3600)
            try:
                await features.ensure_current_season(bot)
            except Exception:
                logging.exception("Не удалось проверить переход на новый сезон")
    season_task = asyncio.create_task(season_rotation_loop())
    try:
        await dp.start_polling(bot)
    finally:
        updater.cancel()
        season_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())