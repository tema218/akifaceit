"""Админ-панель: /admin

Админ (и владелец):
  • 🚫 бан · 😶 мут · ❗ предупреждение — по Telegram ID;
  • ✅ разбан · 🔊 размут · ➖ снять предупреждение;
  • 👥 список всех игроков с Telegram ID;
  • ⚔️ текущие (незавершённые) матчи: состав, карта, голоса за отмену, отмена матча;
  • 🏁 завершённые матчи: скриншот от хоста, ввод счёта игроков и матча, зачёт в профили (results.py);
  • 📜 журнал отмен матчей и изменений счёта/статистики игроков;
  • 📨 обращения в поддержку (Premium-игроки сверху очереди; список и кнопки — в support.py).
Владелец дополнительно:
  • 👑 выдать / забрать админку по Telegram ID;
  • 📋 список админов;
  • ⭐ выдать или продлить Premium по Telegram ID.

Что значат наказания
  • Бан   — доступны только профиль, магазин и поддержка; всё остальное закрыто. Из рейтинга (и топа на
            карточках) игрок пропадает. Срок: 1 / 7 / 30 дней или навсегда.
  • Мут   — нельзя искать матчи, остальное работает. Срок: 30 мин / 1 ч / 12 ч / 24 ч.
  • Предупреждение — 3 предупреждения подряд = автоматический бан навсегда (как в правилах, п. 5.1).
Что разрешено при бане и что закрыто при муте — в BAN_ALLOWED / MUTE_BLOCKED ниже, легко поменять.

Кто кого может наказывать: владельца — никто; администраторов — только владелец; игроков — любой админ.
Админы из таблицы `admins` назначаются владельцем; ADMIN_ID из .env всегда админ и из панели не снимается.

Подключение (см. main() в bot.py):
    await admin.init_admin_db()
    dp.message.outer_middleware(admin.RestrictionMiddleware())
    dp.callback_query.outer_middleware(admin.RestrictionMiddleware())
    dp.include_router(admin.router)       # самым первым
    admin.remove_from_play = remove_from_play
"""
import contextlib
import html
import os
import time
from pathlib import Path
from datetime import datetime

import aiosqlite
from aiogram import BaseMiddleware, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import BaseFilter, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from dotenv import load_dotenv

import cleanup
import i18n
import mapveto
from i18n import t
from shop import DB_PATH, fmt_date, get_premium_until, grant_premium

load_dotenv(Path(__file__).resolve().with_name(".env"))
OWNER_ID = int(os.getenv("OWNER_ID", "6024740907"))
ENV_ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

FOREVER = 9_999_999_999        # «навсегда»: unix-время далеко в будущем
AUTO_BAN_WARNS = 3             # столько предупреждений — автоматический бан навсегда
MAX_REASON = 200

# (подпись кнопки, секунд; None — навсегда)
BAN_CHOICES = [("1 день", 86400), ("7 дней", 7 * 86400), ("30 дней", 30 * 86400), ("Навсегда", None)]
MUTE_CHOICES = [("30 минут", 30 * 60), ("1 час", 3600), ("12 часов", 12 * 3600), ("24 часа", 24 * 3600)]

# Бан: разрешены ТОЛЬКО кнопки с этими префиксами callback_data (профиль, магазин, поддержка, возврат в меню);
# всё остальное блокируется. Ввод текста блокируется в состояниях BAN_BLOCKED_STATES (настройки, пати).
BAN_ALLOWED = ("menu:profile", "profile:", "hist:", "menu:shop", "shop:", "menu:support", "support:", "play:back")
BAN_BLOCKED_STATES = ("SettingsFlow:", "PartyFind:")
# Мут: закрыт только поиск матча
MUTE_BLOCKED = ("menu:play", "mode:")

# цвета плашек статуса на карточке профиля
COLOR_BAN = (255, 96, 96)
COLOR_MUTE = (255, 164, 72)
COLOR_WARN = (255, 208, 64)

router = Router()
_admins: set[int] = set()      # админы из таблицы admins (кэш)
_status_cache: dict[int, tuple[float, dict]] = {}   # user_id -> (время, статус) для middleware

# bot.py подставляет сюда async-функцию (bot, user_id): убрать игрока из очереди поиска и пати
remove_from_play = None
# bot.py подставляет сюда функцию удаления из очереди поиска (мут не должен выкидывать из пати/матча).
remove_from_queue = None
# bot.py подставляет сюда show_main_menu(message, user_id, edit=...) — кнопка «В меню»
open_main_menu = None


# ---------------------------------------------------------------- роли

def is_owner(user_id: int) -> bool:
    return user_id == OWNER_ID


def is_admin(user_id: int) -> bool:
    return user_id in (OWNER_ID, ENV_ADMIN_ID) or user_id in _admins


def admin_ids() -> set[int]:
    """Все, кто сейчас админ (владелец, ADMIN_ID из .env и админы из таблицы) — кому слать уведомления."""
    return {i for i in (OWNER_ID, ENV_ADMIN_ID) if i} | _admins


class StaffFilter(BaseFilter):
    async def __call__(self, event) -> bool:
        user = getattr(event, "from_user", None)
        return bool(user and is_admin(user.id))


class OwnerFilter(BaseFilter):
    async def __call__(self, event) -> bool:
        user = getattr(event, "from_user", None)
        return bool(user and is_owner(user.id))


router.message.filter(StaffFilter())
router.callback_query.filter(StaffFilter())


# ---------------------------------------------------------------- база

async def init_admin_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("PRAGMA table_info(players)")
        cols = {row[1] for row in await cur.fetchall()}
        for col, ddl in (
            ("ban_until", "INTEGER NOT NULL DEFAULT 0"),    # unix-время окончания бана, 0 — нет
            ("ban_reason", "TEXT NOT NULL DEFAULT ''"),
            ("mute_until", "INTEGER NOT NULL DEFAULT 0"),   # unix-время окончания мута, 0 — нет
            ("mute_reason", "TEXT NOT NULL DEFAULT ''"),
            ("warns", "INTEGER NOT NULL DEFAULT 0"),        # активные предупреждения
        ):
            if col not in cols:
                await db.execute(f"ALTER TABLE players ADD COLUMN {col} {ddl}")
        await db.execute(
            """CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                added_by INTEGER NOT NULL,
                added_at INTEGER NOT NULL
            )"""
        )
        await db.commit()
        cur = await db.execute("SELECT user_id FROM admins")
        _admins.clear()
        _admins.update(int(r[0]) for r in await cur.fetchall())


async def get_status(user_id: int) -> dict:
    """Текущие наказания игрока."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT ban_until, ban_reason, mute_until, mute_reason, warns, "
            "COALESCE(match_cooldown_until,0), COALESCE(match_cooldown_reason,'') "
            "FROM players WHERE user_id = ?",
            (user_id,),
        )
        row = await cur.fetchone()
    ban_until, ban_reason, mute_until, mute_reason, warns, cooldown_until, cooldown_reason = row if row else (0, "", 0, "", 0, 0, "")
    now = time.time()
    return {
        "banned": ban_until > now, "ban_until": ban_until, "ban_reason": ban_reason,
        "muted": mute_until > now, "mute_until": mute_until, "mute_reason": mute_reason,
        "warns": warns,
        "match_cooldown": cooldown_until > now, "match_cooldown_until": cooldown_until,
        "match_cooldown_reason": cooldown_reason,
    }


async def player_row(user_id: int):
    """(nickname, game_id) или None."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT nickname, game_id FROM players WHERE user_id = ?", (user_id,))
        return await cur.fetchone()


async def find_by_user_id(user_id: int):
    """(user_id, nickname, game_id) или None."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id, nickname, game_id FROM players WHERE user_id = ?", (user_id,))
        return await cur.fetchone()


# ---------------------------------------------------------------- форматирование

def fmt_left(seconds: float, lang: str = "ru") -> str:
    """Сколько осталось: «2ч 15м», «3д 4ч», «15м» (не меньше минуты)."""
    seconds = max(60, int(seconds) + 59)   # округляем вверх: только что выданный мут на час — «1ч», а не «59м»
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        parts = [(d, "d"), (h, "h")]
    elif h:
        parts = [(h, "h"), (m, "m")]
    else:
        parts = [(m, "m")]
    return " ".join(f"{v}{t(lang, 'adm_u_' + u)}" for v, u in parts if v)


def fmt_until(ts: int, lang: str = "ru") -> str:
    if ts >= FOREVER:
        return t(lang, "adm_forever")
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y %H:%M")


def reason_text(reason: str, lang: str = "ru") -> str:
    return html.escape(reason) if reason else t(lang, "adm_no_reason")


def profile_badges(st: dict, lang: str = "ru") -> list[tuple]:
    """Плашки статуса для карточки профиля: [(текст, цвет, иконка), ...]. Иконки рисует profile_card.py."""
    out = []
    if st["banned"]:
        out.append((t(lang, "adm_badge_ban"), COLOR_BAN, "ban"))
    if st["muted"]:
        left = fmt_left(st["mute_until"] - time.time(), lang)
        out.append((t(lang, "adm_badge_mute", left=left), COLOR_MUTE, "mute"))
    if st["warns"] in (1, 2):     # на 3-м предупреждении игрок уже забанен
        out.append((t(lang, f"adm_badge_warn{st['warns']}"), COLOR_WARN, "warn"))
    if st.get("match_cooldown"):
        left = fmt_left(st["match_cooldown_until"] - time.time(), lang)
        out.append((f"Неявка · {left}" if lang != "en" else f"No-show · {left}", COLOR_WARN, "warn"))
    return out


# ---------------------------------------------------------------- ограничения для забаненных и замученных

class RestrictionMiddleware(BaseMiddleware):
    """Бан: открыты только профиль, магазин и поддержка. Мут: закрыт поиск матча.
    Админы не ограничиваются. Статус кэшируется на пару секунд (сбрасывается при любом наказании)."""

    TTL = 5

    async def _status(self, user_id: int) -> dict:
        hit = _status_cache.get(user_id)
        if hit and time.time() - hit[0] < self.TTL:
            return hit[1]
        st = await get_status(user_id)
        _status_cache[user_id] = (time.time(), st)
        return st

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user")
        if user is None or is_admin(user.id):
            return await handler(event, data)

        st = await self._status(user.id)
        if not (st["banned"] or st["muted"] or st.get("match_cooldown")):
            return await handler(event, data)

        lang = await i18n.get_lang(user.id)
        text = None
        if isinstance(event, CallbackQuery):
            cd = event.data or ""
            if st["banned"] and not cd.startswith(BAN_ALLOWED):
                text = t(lang, "adm_ban_alert", until=fmt_until(st["ban_until"], lang))
            elif st["muted"] and cd.startswith(MUTE_BLOCKED):
                text = t(lang, "adm_mute_alert", left=fmt_left(st["mute_until"] - time.time(), lang))
            elif st.get("match_cooldown") and cd.startswith(MUTE_BLOCKED):
                text = ("⛔ Поиск временно недоступен из-за отказа/неявки. Осталось "
                        + fmt_left(st["match_cooldown_until"] - time.time(), lang))
        elif st["banned"] and (data.get("raw_state") or "").startswith(BAN_BLOCKED_STATES):
            text = t(lang, "adm_ban_alert", until=fmt_until(st["ban_until"], lang))
        if text is None:
            return await handler(event, data)

        if isinstance(event, CallbackQuery):
            await event.answer(text, show_alert=True)
        else:
            await cleanup.temp_reply(event, text)
        return None


# ---------------------------------------------------------------- уведомления игроку

async def tell(bot, user_id: int, build) -> None:
    """Личное сообщение игроку (build: lang -> текст). Не заменяет и не удаляет его окно меню."""
    lang = await i18n.get_lang(user_id)
    try:
        with cleanup.ignore():
            await bot.send_message(user_id, build(lang))
    except (TelegramBadRequest, TelegramForbiddenError):
        pass


# ---------------------------------------------------------------- наказания

def can_punish(actor: int, target: int) -> tuple[bool, str]:
    if target == OWNER_ID:
        return False, "Владельца наказывать нельзя."
    if target == actor:
        return False, "Себя наказывать нельзя."
    if is_admin(target) and not is_owner(actor):
        return False, "Администраторов может наказывать только владелец."
    return True, ""


async def do_sanction(bot, actor: int, kind: str, target: int, choice=None, reason: str = "") -> str:
    """Применяет действие и возвращает текст для админа. choice — (подпись, секунд|None) для бана и мута."""
    if kind in ("ban", "mute", "warn"):
        ok, err = can_punish(actor, target)
        if not ok:
            return f"❌ {err}"
    row = await player_row(target)
    if row is None:
        return "❌ Игрок не найден."
    nick, gid = row
    who = f"<b>{html.escape(nick)}</b> · TG <code>{target}</code>"
    st = await get_status(target)
    _status_cache.pop(target, None)
    now = int(time.time())
    kicked = False

    async with aiosqlite.connect(DB_PATH) as db:
        if kind == "ban":
            until = FOREVER if choice[1] is None else now + choice[1]
            await db.execute("UPDATE players SET ban_until = ?, ban_reason = ? WHERE user_id = ?",
                             (until, reason, target))
            await db.commit()
            kicked = True
            if remove_from_queue is not None:
                remove_from_queue(target)
            await tell(bot, target, lambda L: t(L, "adm_n_ban", until=fmt_until(until, L),
                                                reason=reason_text(reason, L)))
            result = f"✅ {who} забанен: {choice[0].lower()}."

        elif kind == "mute":
            until = now + choice[1]
            await db.execute("UPDATE players SET mute_until = ?, mute_reason = ? WHERE user_id = ?",
                             (until, reason, target))
            await db.commit()
            # Удаляем из очереди сразу после фиксации мута, до любых сетевых await:
            # search_updater не должен успеть подобрать замученного игрока.
            if remove_from_queue is not None:
                try:
                    remove_from_queue(target)
                except Exception:
                    import logging
                    logging.exception("admin: не удалось немедленно удалить замученного игрока из очереди")
            await tell(bot, target, lambda L: t(L, "adm_n_mute", until=fmt_until(until, L),
                                                left=fmt_left(choice[1], L), reason=reason_text(reason, L)))
            result = f"✅ {who} получил мут: {choice[0].lower()}."

        elif kind == "warn":
            await db.execute("UPDATE players SET warns = warns + 1 WHERE user_id = ?", (target,))
            cur = await db.execute("SELECT warns FROM players WHERE user_id = ?", (target,))
            warns = (await cur.fetchone())[0]
            auto_ban = warns >= AUTO_BAN_WARNS
            if auto_ban:
                await db.execute("UPDATE players SET ban_until = ?, ban_reason = ? WHERE user_id = ?",
                                 (FOREVER, f"{AUTO_BAN_WARNS} предупреждения", target))
            await db.commit()
            if auto_ban and remove_from_queue is not None:
                remove_from_queue(target)
            await tell(bot, target, lambda L: t(L, "adm_n_warn", n=min(warns, AUTO_BAN_WARNS),
                                                max=AUTO_BAN_WARNS, reason=reason_text(reason, L)))
            result = f"✅ {who}: предупреждение {min(warns, AUTO_BAN_WARNS)}/{AUTO_BAN_WARNS}."
            if auto_ban:
                kicked = True
                await tell(bot, target, lambda L: t(L, "adm_n_ban", until=fmt_until(FOREVER, L),
                                                    reason=f"{AUTO_BAN_WARNS} " + t(L, "adm_warns_word")))
                result += "\n🚫 Лимит предупреждений — автоматический бан навсегда."

        elif kind == "unban":
            if not st["banned"]:
                return f"ℹ️ {who} сейчас не забанен."
            # после автобана заодно обнуляем предупреждения, иначе человек сразу снова получит бан
            await db.execute(
                "UPDATE players SET ban_until = 0, ban_reason = '', "
                "warns = CASE WHEN warns >= ? THEN 0 ELSE warns END WHERE user_id = ?",
                (AUTO_BAN_WARNS, target),
            )
            await db.commit()
            await tell(bot, target, lambda L: t(L, "adm_n_unban"))
            result = f"✅ Бан снят: {who}."

        elif kind == "unmute":
            # Услуга «Размут» снимает и обычный мут, и отдельный cooldown
            # за отказ/неявку на найденный матч. Они могут существовать независимо.
            cur_cols = await db.execute("PRAGMA table_info(players)")
            player_cols = {r[1] for r in await cur_cols.fetchall()}
            cooldown_active = bool(st.get("match_cooldown"))
            if not st["muted"] and not cooldown_active:
                return f"ℹ️ У {who} сейчас нет мута или блокировки поиска."
            extra = ", match_cooldown_until = 0, match_cooldown_reason = ''" if "match_cooldown_until" in player_cols else ""
            await db.execute(f"UPDATE players SET mute_until = 0, mute_reason = ''{extra} WHERE user_id = ?", (target,))
            await db.commit()
            await tell(bot, target, lambda L: t(L, "adm_n_unmute"))
            result = f"✅ Мут/блокировка поиска сняты: {who}."

        elif kind == "unwarn":
            if st["warns"] <= 0:
                return f"ℹ️ У {who} нет предупреждений."
            await db.execute("UPDATE players SET warns = warns - 1 WHERE user_id = ?", (target,))
            await db.commit()
            left = st["warns"] - 1
            await tell(bot, target, lambda L: t(L, "adm_n_unwarn", n=left))
            result = f"✅ Предупреждение снято: {who} (осталось {left})."

        else:
            return "❌ Неизвестное действие."

    _status_cache.pop(target, None)
    if kind == "mute" and remove_from_queue is not None:
        try:
            remove_from_queue(target)
        except Exception:
            import logging
            logging.exception("admin: не удалось удалить замученного игрока из очереди поиска")
    if kicked and remove_from_play is not None:
        try:
            await remove_from_play(bot, target)
        except Exception:
            import logging
            logging.exception("admin: не удалось убрать забаненного игрока из поиска/пати")
    return result


# ---------------------------------------------------------------- админы и Premium (владелец)

async def nick_of(user_id: int) -> str | None:
    row = await player_row(user_id)
    return row[0] if row else None


async def grant_admin(bot, actor: int, user_id: int) -> str:
    if is_admin(user_id):
        return f"ℹ️ <code>{user_id}</code> уже администратор."
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO admins (user_id, added_by, added_at) VALUES (?, ?, ?)",
                         (user_id, actor, int(time.time())))
        await db.commit()
    _admins.add(user_id)
    await tell(bot, user_id, lambda L: t(L, "adm_n_admin_on"))
    nick = await nick_of(user_id)
    return f"✅ Админка выдана: <code>{user_id}</code>" + (f" ({html.escape(nick)})" if nick else "") + "."


async def revoke_admin(bot, user_id: int) -> str:
    if user_id == OWNER_ID:
        return "❌ У владельца права забрать нельзя."
    if user_id == ENV_ADMIN_ID:
        return "❌ Этот админ задан в .env (ADMIN_ID) — из панели его не снять."
    if user_id not in _admins:
        return f"ℹ️ <code>{user_id}</code> не администратор."
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM admins WHERE user_id = ?", (user_id,))
        await db.commit()
    _admins.discard(user_id)
    await tell(bot, user_id, lambda L: t(L, "adm_n_admin_off"))
    return f"✅ Админка снята: <code>{user_id}</code>."


async def admins_text() -> str:
    lines = ["📋 <b>Администраторы</b>", "", f"👑 Владелец: <code>{OWNER_ID}</code>"]
    rows = []
    if ENV_ADMIN_ID and ENV_ADMIN_ID != OWNER_ID:
        rows.append((ENV_ADMIN_ID, " · из .env, не снимается"))
    rows += [(u, "") for u in sorted(_admins) if u not in (OWNER_ID, ENV_ADMIN_ID)]
    for uid, note in rows:
        nick = await nick_of(uid)
        lines.append(f"🛡 <code>{uid}</code>" + (f" · {html.escape(nick)}" if nick else "") + note)
    if not rows:
        lines.append("\nДругих администраторов пока нет.")
    return "\n".join(lines)


async def take_premium(bot, user_id: int) -> str:
    """Полностью забирает Premium."""
    row = await player_row(user_id)
    if row is None:
        return "❌ Игрок с таким Telegram ID не найден."
    who = f"<b>{html.escape(row[0])}</b> (<code>{user_id}</code>)"
    if await get_premium_until(user_id) <= time.time():
        return f"ℹ️ У {who} нет активного Premium."
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE players SET premium_until = 0 WHERE user_id = ?", (user_id,))
        await db.commit()
    await tell(bot, user_id, lambda L: t(L, "adm_n_prem_off"))
    return f"✅ Premium забран: {who}."


async def give_premium_days(bot, user_id: int, days: int) -> str:
    row = await player_row(user_id)
    if row is None:
        return "❌ Игрок с таким Telegram ID не найден."
    was_active = await get_premium_until(user_id) > time.time()
    async with aiosqlite.connect(DB_PATH) as db:
        until = await grant_premium(db, user_id, days)
        await db.commit()
    who = f"<b>{html.escape(row[0])}</b> (<code>{user_id}</code>)"
    if days < 0:
        if until <= time.time():
            return f"✅ Premium снят: {who}."
        return f"✅ Срок Premium уменьшен: {who} — до {fmt_date(until)}."
    await tell(bot, user_id, lambda L: t(L, "adm_n_prem", date=fmt_date(until)))
    return f"✅ Premium {'продлён' if was_active else 'выдан'}: {who} — до {fmt_date(until)}."


# ---------------------------------------------------------------- интерфейс панели

class AdminFlow(StatesGroup):
    game_id = State()     # ввод Telegram ID игрока (название состояния историческое)
    duration = State()    # выбор срока кнопкой
    reason = State()      # ввод причины
    tg_id = State()       # (владелец) ввод Telegram ID
    prem_days = State()   # (владелец) число дней Premium


ACTION_TITLES = {
    "ban": "🚫 Забанить", "mute": "😶 Замутить", "warn": "❗ Предупреждение",
    "unban": "✅ Разбанить", "unmute": "🔊 Размутить", "unwarn": "➖ Снять предупреждение",
}


def panel_text(user_id: int) -> str:
    role = "👑 Владелец" if is_owner(user_id) else "🛡 Администратор"
    return f"🛡 <b>Админ-панель</b> · {role}\n\nВыбери нужный раздел:"


def _section_kb(section: str, user_id: int | None = None) -> InlineKeyboardMarkup:
    if section == "matches":
        rows = [
            [InlineKeyboardButton(text="⚔️ Текущие", callback_data="adm:matches:0"),
             InlineKeyboardButton(text="🏁 Завершённые", callback_data="adm:done:0")],
        ]
    elif section == "history":
        rows = [[InlineKeyboardButton(text="📜 Открыть журнал изменений", callback_data="adm:history:0")]]
    elif section == "punishments":
        rows = [
            [InlineKeyboardButton(text="🚫 Бан", callback_data="adm:act:ban"),
             InlineKeyboardButton(text="😶 Мут", callback_data="adm:act:mute")],
            [InlineKeyboardButton(text="❗ Предупредить", callback_data="adm:act:warn")],
            [InlineKeyboardButton(text="✅ Разбан", callback_data="adm:act:unban"),
             InlineKeyboardButton(text="🔊 Размут", callback_data="adm:act:unmute")],
            [InlineKeyboardButton(text="➖ Снять предупреждение", callback_data="adm:act:unwarn")],
        ]
    elif section == "admins":
        rows = [
            [InlineKeyboardButton(text="👑 Выдать админку", callback_data="adm:own:grant"),
             InlineKeyboardButton(text="❌ Забрать", callback_data="adm:own:revoke")],
            [InlineKeyboardButton(text="📋 Список админов", callback_data="adm:own:list")],
        ]
    elif section == "premium":
        rows = [
            [InlineKeyboardButton(text="⭐ Выдать Premium", callback_data="adm:own:prem"),
             InlineKeyboardButton(text="🗑 Забрать Premium", callback_data="adm:own:unprem")],
        ]
    else:
        rows = []
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="adm:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def panel_kb(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="⚔️ Матчи", callback_data="adm:section:matches"),
         InlineKeyboardButton(text="⚖️ Наказания", callback_data="adm:section:punishments")],
        [InlineKeyboardButton(text="📜 История изменений", callback_data="adm:section:history")],
    ]
    if is_owner(user_id):
        rows.append([
            InlineKeyboardButton(text="🛡 Админы", callback_data="adm:section:admins"),
            InlineKeyboardButton(text="⭐ Premium", callback_data="adm:section:premium"),
        ])
    rows.append([
        InlineKeyboardButton(text="📨 Обращения", callback_data="support:alist:0"),
        InlineKeyboardButton(text="👥 Игроки", callback_data="adm:users:0"),
    ])
    rows.append([InlineKeyboardButton(text="⬅️ В меню", callback_data="adm:close")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def home_kb(section: str = "home") -> InlineKeyboardMarkup:
    callback = f"adm:section:{section}" if section in ("matches", "punishments", "admins", "premium", "history") else "adm:home"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад", callback_data=callback)]])


def duration_kb(kind: str) -> InlineKeyboardMarkup:
    choices = BAN_CHOICES if kind == "ban" else MUTE_CHOICES
    rows = [[InlineKeyboardButton(text=label, callback_data=f"adm:dur:{i}") for i, (label, _) in enumerate(choices)]]
    rows.append([InlineKeyboardButton(text="⬅️ К наказаниям", callback_data="adm:section:punishments")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def reason_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏭ Без причины", callback_data="adm:noreason")],
        [InlineKeyboardButton(text="⬅️ К наказаниям", callback_data="adm:section:punishments")],
    ])


def prem_days_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="+30 дней", callback_data="adm:pdays:30"),
         InlineKeyboardButton(text="+90 дней", callback_data="adm:pdays:90")],
        [InlineKeyboardButton(text="⬅️ К Premium", callback_data="adm:section:premium")],
    ])


async def edit(bot, chat_id: int, msg_id: int, text: str, kb: InlineKeyboardMarkup | None = None) -> None:
    with contextlib.suppress(TelegramBadRequest):
        await bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, reply_markup=kb)


async def drop(message: Message) -> None:
    with contextlib.suppress(TelegramBadRequest):
        await message.delete()


async def status_line(user_id: int) -> str:
    st = await get_status(user_id)
    parts = []
    if st["banned"]:
        parts.append("🚫 бан до " + fmt_until(st["ban_until"]))
    if st["muted"]:
        parts.append("😶 мут " + fmt_left(st["mute_until"] - time.time()))
    if st["warns"]:
        parts.append(f"❗ предупреждений: {st['warns']}")
    return "; ".join(parts) if parts else "без наказаний"


# ---- вход и навигация

@router.message(Command("admin"), F.chat.type == "private")
async def open_panel(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(panel_text(message.from_user.id), reply_markup=panel_kb(message.from_user.id))


@router.callback_query(F.data == "menu:admin")
async def open_from_menu(call: CallbackQuery, state: FSMContext):
    """Кнопка «🛡 Админ-панель» в главном меню."""
    await state.clear()
    await edit(call.bot, call.message.chat.id, call.message.message_id,
               panel_text(call.from_user.id), panel_kb(call.from_user.id))
    await call.answer()


@router.callback_query(F.data == "adm:home")
async def go_home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await edit(call.bot, call.message.chat.id, call.message.message_id,
               panel_text(call.from_user.id), panel_kb(call.from_user.id))
    await call.answer()


@router.callback_query(F.data.regexp(r"^adm:section:(matches|punishments|admins|premium|history)$"))
async def open_section(call: CallbackQuery, state: FSMContext):
    section = call.data.split(":")[2]
    if section in ("admins", "premium") and not is_owner(call.from_user.id):
        await call.answer("Этот раздел доступен только владельцу.", show_alert=True)
        return
    await state.clear()
    titles = {
        "matches": "⚔️ <b>Матчи</b>\nТекущие и завершённые матчи.",
        "punishments": "⚖️ <b>Наказания</b>\nВыдача и снятие ограничений игроков.",
        "admins": "🛡 <b>Администраторы</b>\nУправление правами доступа.",
        "premium": "⭐ <b>Premium</b>\nВыдача и отключение Premium.",
        "history": "📜 <b>История изменений</b>\nОтмена матчей, изменение счёта и статистики игроков.",
    }
    await edit(call.bot, call.message.chat.id, call.message.message_id, titles[section],
               _section_kb(section, call.from_user.id))
    await call.answer()


@router.callback_query(F.data == "adm:close")
async def close_panel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.answer()
    if open_main_menu is not None:      # возвращаемся в главное меню на месте панели
        await open_main_menu(call.message, call.from_user.id, edit=True)
    else:
        with contextlib.suppress(TelegramBadRequest):
            await call.message.delete()


# ---- наказания: выбор действия -> игровой ID -> срок -> причина

@router.callback_query(F.data.regexp(r"^adm:act:(ban|mute|warn|unban|unmute|unwarn)$"))
async def pick_action(call: CallbackQuery, state: FSMContext):
    kind = call.data.split(":")[2]
    await state.set_state(AdminFlow.game_id)
    await state.update_data(kind=kind, section="punishments", chat_id=call.message.chat.id, msg_id=call.message.message_id)
    await edit(call.bot, call.message.chat.id, call.message.message_id,
               f"{ACTION_TITLES[kind]}\n\nВведи <b>Telegram ID</b> игрока:", home_kb("punishments"))
    await call.answer()


@router.message(AdminFlow.game_id, F.text, ~F.text.startswith("/"))
async def got_game_id(message: Message, state: FSMContext):
    data = await state.get_data()
    kind, chat_id, msg_id = data["kind"], data["chat_id"], data["msg_id"]
    bot = message.bot
    await drop(message)
    raw = message.text.strip()
    if not raw.isdigit() or int(raw) <= 0:
        await edit(bot, chat_id, msg_id, "❌ Telegram ID — это число. Введи ещё раз:", home_kb("punishments"))
        return
    player = await find_by_user_id(int(raw))
    if player is None:
        await edit(bot, chat_id, msg_id, f"❌ Игрок с Telegram ID <code>{raw}</code> не найден. Введи другой ID:", home_kb("punishments"))
        return
    target, nick, gid = player
    if kind in ("ban", "mute", "warn"):
        ok, err = can_punish(message.from_user.id, target)
        if not ok:
            await edit(bot, chat_id, msg_id, f"❌ {err} Введи другой ID:", home_kb("punishments"))
            return
    await state.update_data(target=target)
    who = f"<b>{html.escape(nick)}</b> · TG <code>{target}</code>\nСейчас: {await status_line(target)}"

    if kind in ("ban", "mute"):
        await state.set_state(AdminFlow.duration)
        await edit(bot, chat_id, msg_id, f"{ACTION_TITLES[kind]}\n\n{who}\n\nВыбери срок:", duration_kb(kind))
    elif kind == "warn":
        await state.set_state(AdminFlow.reason)
        await edit(bot, chat_id, msg_id,
                   f"{ACTION_TITLES[kind]}\n\n{who}\n\nНапиши причину (до {MAX_REASON} символов):", reason_kb())
    else:
        text = await do_sanction(bot, message.from_user.id, kind, target)
        await state.clear()
        await edit(bot, chat_id, msg_id, text, home_kb("punishments"))


@router.callback_query(AdminFlow.duration, F.data.regexp(r"^adm:dur:\d$"))
async def got_duration(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    kind = data["kind"]
    choices = BAN_CHOICES if kind == "ban" else MUTE_CHOICES
    idx = int(call.data.split(":")[2])
    if idx >= len(choices):
        await call.answer()
        return
    await state.update_data(dur_idx=idx)
    await state.set_state(AdminFlow.reason)
    await edit(call.bot, data["chat_id"], data["msg_id"],
               f"{ACTION_TITLES[kind]} · {choices[idx][0].lower()}\n\nНапиши причину (до {MAX_REASON} символов):",
               reason_kb())
    await call.answer()


async def finish_sanction(bot, state: FSMContext, actor: int, reason: str) -> None:
    data = await state.get_data()
    await state.clear()
    kind = data["kind"]
    section = data.get("section", "punishments")
    choice = None
    if kind in ("ban", "mute"):
        choice = (BAN_CHOICES if kind == "ban" else MUTE_CHOICES)[data["dur_idx"]]
    text = await do_sanction(bot, actor, kind, data["target"], choice, reason)
    await edit(bot, data["chat_id"], data["msg_id"], text, home_kb(section))


@router.message(AdminFlow.reason, F.text, ~F.text.startswith("/"))
async def got_reason(message: Message, state: FSMContext):
    reason = message.text.strip()
    await drop(message)
    if len(reason) > MAX_REASON:
        await cleanup.temp_reply(message, f"❌ Причина слишком длинная (максимум {MAX_REASON} символов).")
        return
    await finish_sanction(message.bot, state, message.from_user.id, reason)


@router.callback_query(AdminFlow.reason, F.data == "adm:noreason")
async def no_reason(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await finish_sanction(call.bot, state, call.from_user.id, "")


# ---- владелец: админки и Premium

@router.callback_query(OwnerFilter(), F.data.regexp(r"^adm:own:(grant|revoke|prem|unprem)$"))
async def own_pick(call: CallbackQuery, state: FSMContext):
    own = call.data.split(":")[2]
    await state.set_state(AdminFlow.tg_id)
    section = "admins" if own in ("grant", "revoke") else "premium"
    await state.update_data(own=own, section=section, chat_id=call.message.chat.id, msg_id=call.message.message_id)
    title = {"grant": "👑 Выдать админку", "revoke": "❌ Забрать админку", "prem": "⭐ Premium", "unprem": "🗑 Забрать Premium"}[own]
    await edit(call.bot, call.message.chat.id, call.message.message_id,
               f"{title}\n\nВведи <b>Telegram ID</b> (число):", home_kb(section))
    await call.answer()


@router.callback_query(OwnerFilter(), F.data == "adm:own:list")
async def own_list(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await edit(call.bot, call.message.chat.id, call.message.message_id, await admins_text(), home_kb("admins"))
    await call.answer()


@router.message(OwnerFilter(), AdminFlow.tg_id, F.text, ~F.text.startswith("/"))
async def got_tg_id(message: Message, state: FSMContext):
    data = await state.get_data()
    own, chat_id, msg_id = data["own"], data["chat_id"], data["msg_id"]
    bot = message.bot
    await drop(message)
    raw = message.text.strip()
    if not raw.isdigit() or int(raw) <= 0:
        await edit(bot, chat_id, msg_id, "❌ Telegram ID — это число. Введи ещё раз:", home_kb(data.get("section", "home")))
        return
    uid = int(raw)
    if own == "grant":
        text = await grant_admin(bot, message.from_user.id, uid)
    elif own == "revoke":
        text = await revoke_admin(bot, uid)
    elif own == "unprem":
        text = await take_premium(bot, uid)
    else:
        row = await player_row(uid)
        if row is None:
            await edit(bot, chat_id, msg_id, "❌ Игрок с таким Telegram ID не зарегистрирован. Введи другой ID:",
                       home_kb(data.get("section", "home")))
            return
        until = await get_premium_until(uid)
        status = f"Premium до {fmt_date(until)}" if until > time.time() else "Premium нет"
        await state.update_data(target=uid)
        await state.set_state(AdminFlow.prem_days)
        await edit(
            bot, chat_id, msg_id,
            f"⭐ <b>{html.escape(row[0])}</b> · TG <code>{uid}</code>\n{status}\n\n"
            "На сколько дней выдать? Нажми кнопку или напиши число. Если Premium уже есть, дни добавятся к концу срока. "
            "Отрицательное число — уменьшить срок.",
            prem_days_kb(),
        )
        return
    await state.clear()
    await edit(bot, chat_id, msg_id, text, home_kb(data.get("section", "home")))


async def finish_premium(bot, state: FSMContext, days: int) -> None:
    data = await state.get_data()
    await state.clear()
    text = await give_premium_days(bot, data["target"], days)
    await edit(bot, data["chat_id"], data["msg_id"], text, home_kb(data.get("section", "premium")))


@router.callback_query(OwnerFilter(), AdminFlow.prem_days, F.data.regexp(r"^adm:pdays:(30|90)$"))
async def prem_days_button(call: CallbackQuery, state: FSMContext):
    await call.answer()
    await finish_premium(call.bot, state, int(call.data.split(":")[2]))


@router.message(OwnerFilter(), AdminFlow.prem_days, F.text, ~F.text.startswith("/"))
async def prem_days_text(message: Message, state: FSMContext):
    raw = message.text.strip()
    await drop(message)
    if not raw.lstrip("-").isdigit() or int(raw) == 0 or abs(int(raw)) > 3650:
        await cleanup.temp_reply(message, "❌ Введи целое число дней (не 0, не больше 3650 по модулю).")
        return
    await finish_premium(message.bot, state, int(raw))


# ---- список игроков

USERS_PER_PAGE = 20


async def users_page(page: int) -> tuple[str, InlineKeyboardMarkup]:
    now = time.time()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM players")
        total = (await cur.fetchone())[0]
        pages = max(1, -(-total // USERS_PER_PAGE))
        page = min(max(page, 0), pages - 1)
        cur = await db.execute(
            "SELECT user_id, nickname, premium_until, ban_until, mute_until FROM players "
            "ORDER BY lower(nickname), user_id LIMIT ? OFFSET ?", (USERS_PER_PAGE, page * USERS_PER_PAGE))
        rows = await cur.fetchall()
    lines = [f"👥 <b>Игроки</b> · всего {total}", "⭐ Premium · 🚫 бан · 😶 мут", ""]
    for i, (uid, nick, prem, ban, mute) in enumerate(rows, start=page * USERS_PER_PAGE + 1):
        marks = ("⭐" if prem > now else "") + ("🚫" if ban > now else "") + ("😶" if mute > now else "")
        lines.append(f"{i}. {html.escape(nick or '—')} · <code>{uid}</code> {marks}".rstrip())
    if not rows:
        lines.append("Игроков пока нет.")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"adm:users:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"adm:users:{page}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"adm:users:{page + 1}"))
    kb = [nav] if nav else []
    kb.append([InlineKeyboardButton(text="⬅️ В панель", callback_data="adm:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb)


@router.callback_query(F.data.regexp(r"^adm:users:\d+$"))
async def show_users(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await users_page(int(call.data.split(":")[2]))
    await edit(call.bot, call.message.chat.id, call.message.message_id, text, kb)
    await call.answer()


# ---- текущие матчи

MATCHES_PER_PAGE = 8
cancel_match = None     # bot.py подставляет: async (bot, match_id) — отменить матч, игроки получат уведомление
log_active_match_cancel = None  # bot.py подставляет журналирование отмены активного матча


def _match_label(v) -> str:
    where = mapveto.map_label(v.map) if v.map else "🗺 бан карт"
    return f"#{v.match_id} · {v.mode} · {where} · {int(time.time() - v.created) // 60} мин"


def match_text(v) -> str:
    where = mapveto.map_label(v.map) if v.map else "идёт бан карт"
    lines = [f"⚔️ <b>Матч #{v.match_id}</b> · {v.mode}" + (" · аимка" if v.duel else ""), f"Карта: {where}",
             f"Идёт: {int(time.time() - v.created) // 60} мин",
             f"Голосов за отмену: {v.vote_count()}/{v.need_votes()}", ""]
    titles = (("Игрок 1", "Игрок 2") if v.duel else
              (f"Команда {mapveto.side_label(v.sides[0])}", f"Команда {mapveto.side_label(v.sides[1])}"))
    for title, team in ((titles[0], v.team_a), (titles[1], v.team_b)):
        lines.append(f"<b>{title}</b>")
        lines += [f"{'👑' if p.user_id in v.captains else '•'} {html.escape(p.nickname)} · <code>{p.user_id}</code>"
                  for p in team]
        lines.append("")
    return "\n".join(lines).rstrip()


async def matches_page(page: int) -> tuple[str, InlineKeyboardMarkup]:
    vs = sorted(mapveto.vetos.values(), key=lambda v: v.created)
    pages = max(1, -(-len(vs) // MATCHES_PER_PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = vs[page * MATCHES_PER_PAGE:(page + 1) * MATCHES_PER_PAGE]
    text = f"⚔️ <b>Текущие матчи</b> · {len(vs)}\nНезавершённые матчи: можно посмотреть состав и отменить."
    if not vs:
        text += "\n\nСейчас матчей нет."
    rows = [[InlineKeyboardButton(text=_match_label(v), callback_data=f"adm:match:{v.match_id}")] for v in chunk]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"adm:matches:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"adm:matches:{page}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"adm:matches:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="⬅️ К разделу Матчи", callback_data="adm:section:matches")])
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


def _to_matches_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ К матчам", callback_data="adm:matches:0")]])


@router.callback_query(F.data.regexp(r"^adm:matches:\d+$"))
async def show_matches(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await matches_page(int(call.data.split(":")[2]))
    await edit(call.bot, call.message.chat.id, call.message.message_id, text, kb)
    await call.answer()


@router.callback_query(F.data.regexp(r"^adm:match:\d+$"))
async def show_match(call: CallbackQuery):
    v = mapveto.vetos.get(int(call.data.split(":")[2]))
    if v is None:
        await call.answer("Этот матч уже завершён или отменён.", show_alert=True)
        text, kb = await matches_page(0)
        await edit(call.bot, call.message.chat.id, call.message.message_id, text, kb)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отменить матч", callback_data=f"adm:mcancel:{v.match_id}")],
        [InlineKeyboardButton(text="🔄 Обновить", callback_data=f"adm:match:{v.match_id}")],
        [InlineKeyboardButton(text="⬅️ К матчам", callback_data="adm:matches:0")],
    ])
    await edit(call.bot, call.message.chat.id, call.message.message_id, match_text(v), kb)
    await call.answer()


@router.callback_query(F.data.regexp(r"^adm:mcancel:\d+$"))
async def match_cancel_ask(call: CallbackQuery):
    v = mapveto.vetos.get(int(call.data.split(":")[2]))
    if v is None:
        await call.answer("Этот матч уже завершён или отменён.", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да, отменить", callback_data=f"adm:mcok:{v.match_id}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"adm:match:{v.match_id}")],
    ])
    await edit(call.bot, call.message.chat.id, call.message.message_id,
               f"❓ Отменить матч <b>#{v.match_id}</b> ({v.mode})?\nВсе игроки получат уведомление и вернутся в меню.", kb)
    await call.answer()


@router.callback_query(F.data.regexp(r"^adm:mcok:\d+$"))
async def match_cancel_do(call: CallbackQuery):
    match_id = int(call.data.split(":")[2])
    if match_id not in mapveto.vetos or cancel_match is None:
        await call.answer("Этот матч уже завершён или отменён.", show_alert=True)
        await edit(call.bot, call.message.chat.id, call.message.message_id, "ℹ️ Матч уже не идёт.", _to_matches_kb())
        return
    await cancel_match(call.bot, match_id)
    if log_active_match_cancel is not None:
        try:
            await log_active_match_cancel(match_id, call.from_user.id)
        except Exception:
            logging.exception("admin: не удалось записать отмену активного матча в журнал")
    await edit(call.bot, call.message.chat.id, call.message.message_id,
               f"✅ Матч <b>#{match_id}</b> отменён.", _to_matches_kb())
    await call.answer()


# ---- «не то» в состояниях панели

@router.message(AdminFlow.duration, F.text, ~F.text.startswith("/"))
async def duration_text(message: Message):
    await cleanup.temp_reply(message, "Выбери срок кнопкой ⬆️")


@router.message(StateFilter(AdminFlow), ~F.text)
async def wrong_input(message: Message):
    await cleanup.temp_reply(message, "❌ Отправь текстовое сообщение.")


# ---------------------------------------------------------------- тексты игрокам (регистрируются в i18n)

i18n._T.update({
    "m_admin": ("🛡 Админ-панель", "🛡 Admin panel"),
    "adm_u_d": ("д", "d"), "adm_u_h": ("ч", "h"), "adm_u_m": ("м", "m"),
    "adm_forever": ("навсегда", "permanently"),
    "adm_no_reason": ("не указана", "not specified"),
    "adm_warns_word": ("предупреждения", "warnings"),

    # плашки в профиле
    "adm_badge_ban": ("Забанен", "Banned"),
    "adm_badge_mute": ("Мут {left}", "Muted {left}"),
    "adm_badge_warn1": ("1 предупреждение", "1 warning"),
    "adm_badge_warn2": ("2 предупреждения", "2 warnings"),

    # всплывающие окна при запрещённых действиях
    "adm_ban_alert": ("🚫 Ты забанен (срок: {until}). Доступны только профиль, магазин и поддержка.",
                      "🚫 You are banned (until: {until}). Only profile, shop and support are available."),
    "adm_mute_alert": ("😶 У тебя мут (осталось {left}): поиск матча недоступен.",
                       "😶 You are muted ({left} left): matchmaking is unavailable."),

    # личные уведомления
    "adm_n_ban": (
        "🚫 <b>Ты забанен</b>\nСрок: {until}\nПричина: {reason}\n\n"
        "Доступны только профиль, магазин и поддержка. Обжаловать бан можно через раздел «Поддержка».",
        "🚫 <b>You have been banned</b>\nUntil: {until}\nReason: {reason}\n\n"
        "Only your profile, the shop and support are available. You can appeal in the “Support” section."),
    "adm_n_mute": (
        "😶 <b>Тебе выдан мут</b>\nДо: {until} (осталось {left})\nПричина: {reason}\n\n"
        "Пока мут активен, поиск матчей недоступен.",
        "😶 <b>You have been muted</b>\nUntil: {until} ({left} left)\nReason: {reason}\n\n"
        "While the mute is active, matchmaking is unavailable."),
    "adm_n_warn": (
        "❗ <b>Предупреждение {n}/{max}</b>\nПричина: {reason}\n\nТри предупреждения — бан.",
        "❗ <b>Warning {n}/{max}</b>\nReason: {reason}\n\nThree warnings result in a ban."),
    "adm_n_unban": ("✅ Бан снят. Можно снова играть.", "✅ Your ban was lifted. You can play again."),
    "adm_n_unmute": ("✅ Мут снят.", "✅ Your mute was lifted."),
    "adm_n_unwarn": ("✅ Одно предупреждение снято. Осталось: {n}.", "✅ One warning was removed. Left: {n}."),
    "adm_n_admin_on": ("🛡 Тебе выданы права администратора. Панель — команда /admin.",
                       "🛡 You were given administrator rights. Open the panel with /admin."),
    "adm_n_admin_off": ("Права администратора сняты.", "Your administrator rights were removed."),
    "adm_n_prem_off": ("⭐ Твой Premium был отключён.", "⭐ Your Premium was removed."),
    "adm_n_prem": ("⭐ <b>Тебе выдан Premium</b>\nДействует до {date}.",
                   "⭐ <b>Premium granted</b>\nValid until {date}."),
})