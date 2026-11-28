"""Кланы Aki faceit: создание, аватар, тег, приглашения по игровому ID и состав до 10 игроков."""
from __future__ import annotations

import html
import logging
import time

import aiosqlite
from aiogram import F, Router
from aiogram.filters import Command
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from game_id_utils import is_valid_game_id
from shop import DB_PATH

router = Router()
MAX_CLAN_MEMBERS = 10
build_profile_image = None  # async (bot, user_id, theme=None) -> (jpeg_bytes, data) | None


class ClanFlow(StatesGroup):
    create_name = State()
    create_tag = State()
    create_avatar = State()
    invite_game_id = State()


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS clans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            tag TEXT NOT NULL,
            owner_user_id INTEGER NOT NULL,
            avatar_file_id TEXT,
            created_at INTEGER NOT NULL
        )""")
        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_clans_name_nocase ON clans(name COLLATE NOCASE)")
        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_clans_tag_nocase ON clans(tag COLLATE NOCASE)")
        await db.execute("""CREATE TABLE IF NOT EXISTS clan_members (
            clan_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL UNIQUE,
            role TEXT NOT NULL DEFAULT 'member',
            joined_at INTEGER NOT NULL,
            PRIMARY KEY(clan_id,user_id)
        )""")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_clan_members_clan ON clan_members(clan_id,joined_at)")
        await db.execute("""CREATE TABLE IF NOT EXISTS clan_invites (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clan_id INTEGER NOT NULL,
            inviter_user_id INTEGER NOT NULL,
            target_user_id INTEGER NOT NULL,
            target_game_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            responded_at INTEGER NOT NULL DEFAULT 0
        )""")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_clan_invites_target ON clan_invites(target_user_id,status)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_clan_invites_clan ON clan_invites(clan_id,status)")
        await db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_clan_invites_pending_unique ON clan_invites(clan_id,target_user_id) WHERE status='pending'")
        await db.execute("""CREATE TABLE IF NOT EXISTS clan_points_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            clan_id INTEGER NOT NULL,
            tournament_id INTEGER NOT NULL,
            event_key TEXT NOT NULL UNIQUE,
            points INTEGER NOT NULL,
            season_key TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_clan_points_season ON clan_points_events(season_key,clan_id)")
        await db.execute("""CREATE TABLE IF NOT EXISTS clan_season_rewards (
            season_key TEXT PRIMARY KEY,
            prize_text TEXT NOT NULL DEFAULT '',
            winner_clan_id INTEGER,
            winner_points INTEGER NOT NULL DEFAULT 0,
            announced_at INTEGER NOT NULL DEFAULT 0
        )""")
        # Перенос старого формата ключей сезона (2026Q4) к единому 2026-Q4.
        cur = await db.execute("SELECT DISTINCT season_key FROM clan_points_events")
        old_keys = [str(r[0]) for r in await cur.fetchall()]
        for old_key in old_keys:
            if len(old_key) == 6 and old_key[:4].isdigit() and old_key[4:5] == "Q" and old_key[5:].isdigit():
                new_key = old_key[:4] + "-Q" + old_key[5:]
                await db.execute("UPDATE clan_points_events SET season_key=? WHERE season_key=?", (new_key, old_key))
        await db.commit()


async def get_clan_for_user(user_id: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT c.*,cm.role FROM clans c JOIN clan_members cm ON cm.clan_id=c.id WHERE cm.user_id=? LIMIT 1",
            (user_id,),
        )
        row = await cur.fetchone()
        return dict(row) if row else None


async def get_clan_members(clan_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT p.user_id,p.nickname,p.game_id,cm.role,cm.joined_at "
            "FROM clan_members cm JOIN players p ON p.user_id=cm.user_id "
            "WHERE cm.clan_id=? ORDER BY CASE cm.role WHEN 'owner' THEN 0 ELSE 1 END,cm.joined_at,p.nickname",
            (clan_id,),
        )
        return [dict(row) for row in await cur.fetchall()]


def _clan_text(clan: dict, members: list[dict], viewer_id: int) -> str:
    owner = int(clan["owner_user_id"])
    lines = [
        f"🛡 <b>{html.escape(clan['name'])}</b>  <code>[{html.escape(clan['tag'])}]</code>",
        f"Участники: <b>{len(members)}/{MAX_CLAN_MEMBERS}</b>",
        f"Капитан: <b>{html.escape(next((m['nickname'] for m in members if int(m['user_id']) == owner), 'Неизвестен'))}</b>",
        "",
        "<b>Состав:</b>",
    ]
    for index, member in enumerate(members, 1):
        role = "👑 Капитан" if int(member["user_id"]) == owner else ("⭐ Солидер" if member.get("role") == "coleader" else "Игрок")
        you = " · <i>ты</i>" if int(member["user_id"]) == viewer_id else ""
        lines.append(
            f"{index}. <b>{html.escape(member['nickname'])}</b> — <code>{html.escape(member['game_id'])}</code> · {role}{you}"
        )
    return "\n".join(lines)


def _clan_keyboard(clan: dict, members: list[dict], viewer_id: int, can_invite: bool = True) -> InlineKeyboardMarkup:
    owner = int(clan["owner_user_id"]) == viewer_id
    manager = owner or clan.get("role") == "coleader"
    rows = []
    if manager:
        if can_invite:
            rows.append([InlineKeyboardButton(text="➕ Пригласить по игровому ID", callback_data="clan:invite")])
        rows.append([InlineKeyboardButton(text="👥 Управление составом", callback_data="clan:members")])
        if owner:
            rows.append([InlineKeyboardButton(text="🗑 Расформировать клан", callback_data="clan:disband")])
    else:
        rows.append([InlineKeyboardButton(text="🚪 Покинуть клан", callback_data="clan:leave")])
    rows.append([InlineKeyboardButton(text="📨 Приглашения", callback_data="clan:inbox")])
    rows.append([InlineKeyboardButton(text="⬅️ В меню", callback_data="play:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)




async def award_tournament_match_points(tournament_id: int, match_id: int, team_a_id: int, team_b_id: int, winner_team_id: int) -> None:
    """Идемпотентно начисляет +3 победителю и -2 проигравшему клану за матч турнира."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("Europe/Amsterdam"))
    season_key = f"{now.year}-Q{(now.month-1)//3+1}"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory=aiosqlite.Row
        cur=await db.execute("SELECT id,clan_id FROM tournament_teams WHERE id IN (?,?)",(team_a_id,team_b_id))
        teams={int(r["id"]):r["clan_id"] for r in await cur.fetchall()}
        if set(teams) != {int(team_a_id),int(team_b_id)}:
            return
        for team_id, pts in ((int(winner_team_id),3),(int(team_b_id if winner_team_id==team_a_id else team_a_id),-2)):
            clan_id=teams.get(team_id)
            if clan_id is None: continue
            await db.execute("INSERT OR IGNORE INTO clan_points_events(clan_id,tournament_id,event_key,points,season_key,created_at) VALUES(?,?,?,?,?,?)",
                (int(clan_id),int(tournament_id),f"match:{match_id}:clan:{int(clan_id)}",pts,season_key,int(time.time())))
        await db.commit()


async def award_tournament_champion(tournament_id: int, team_id: int) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now=datetime.now(ZoneInfo("Europe/Amsterdam")); season_key=f"{now.year}-Q{(now.month-1)//3+1}"
    async with aiosqlite.connect(DB_PATH) as db:
        cur=await db.execute("SELECT clan_id FROM tournament_teams WHERE id=? AND tournament_id=?",(team_id,tournament_id)); row=await cur.fetchone()
        if not row or row[0] is None: return
        clan_id=int(row[0])
        await db.execute("INSERT OR IGNORE INTO clan_points_events(clan_id,tournament_id,event_key,points,season_key,created_at) VALUES(?,?,?,?,?,?)",
            (clan_id,int(tournament_id),f"champion:{tournament_id}:clan:{clan_id}",5,season_key,int(time.time())))
        await db.commit()


async def clan_points_top(limit: int = 10) -> list[tuple]:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now=datetime.now(ZoneInfo("Europe/Amsterdam")); season_key=f"{now.year}-Q{(now.month-1)//3+1}"
    async with aiosqlite.connect(DB_PATH) as db:
        cur=await db.execute(
            "SELECT c.id,c.name,c.tag,c.avatar_file_id, "
            "COALESCE((SELECT SUM(e.points) FROM clan_points_events e WHERE e.clan_id=c.id AND e.season_key=?),0) points, "
            "(SELECT COUNT(*) FROM clan_members cm WHERE cm.clan_id=c.id) members "
            "FROM clans c ORDER BY points DESC,c.name COLLATE NOCASE LIMIT ?", (season_key,limit))
        return await cur.fetchall()


async def set_clan_season_prize(prize_text: str) -> str:
    from features import current_season_key
    key = current_season_key()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO clan_season_rewards(season_key,prize_text) VALUES(?,?) "
            "ON CONFLICT(season_key) DO UPDATE SET prize_text=excluded.prize_text", (key, prize_text.strip()))
        await db.commit()
    return key


async def close_clan_season(bot, season_key: str, season_title: str = "") -> None:
    """Lock in the season champion and announce the configured clan prize."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT c.id,c.name,c.tag,COALESCE(SUM(e.points),0) points "
            "FROM clans c LEFT JOIN clan_points_events e ON e.clan_id=c.id AND e.season_key=? "
            "GROUP BY c.id ORDER BY points DESC,c.name COLLATE NOCASE LIMIT 1", (season_key,))
        winner = await cur.fetchone()
        cur = await db.execute("SELECT prize_text,announced_at FROM clan_season_rewards WHERE season_key=?", (season_key,))
        reward = await cur.fetchone()
        if not winner or int(winner["points"] or 0) <= 0:
            return
        prize = str(reward["prize_text"] or "").strip() if reward else ""
        if reward and int(reward["announced_at"] or 0):
            return
        await db.execute(
            "INSERT INTO clan_season_rewards(season_key,prize_text,winner_clan_id,winner_points,announced_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(season_key) DO UPDATE SET winner_clan_id=excluded.winner_clan_id, "
            "winner_points=excluded.winner_points,announced_at=excluded.announced_at",
            (season_key, prize, int(winner["id"]), int(winner["points"]), int(time.time())))
        cur = await db.execute("SELECT user_id FROM clan_members WHERE clan_id=?", (int(winner["id"]),))
        member_ids = [int(r[0]) for r in await cur.fetchall()]
        await db.commit()
    heading = f"🏆 <b>Лучший клан сезона {html.escape(season_title or season_key)} — {html.escape(str(winner['name']))} [{html.escape(str(winner['tag']))}]!</b>"
    reward_line = f"\n🎁 Приз сезона: <b>{html.escape(prize)}</b>" if prize else "\n🎁 Приз будет объявлен администратором."
    notice = heading + f"\nОчки: <b>{int(winner['points'])}</b>" + reward_line
    for uid in member_ids:
        try:
            await bot.send_message(uid, notice)
        except Exception:
            logging.debug("Не удалось отправить награду сезона клана игроку %s", uid, exc_info=True)


@router.message(Command("clanreward"))
async def clan_reward_command(message: Message):
    import admin
    if not admin.is_admin(message.from_user.id):
        return
    prize = (message.text or "").partition(" ")[2].strip()
    if not prize:
        await message.answer("Использование: <code>/clanreward текст приза</code> — задаёт награду лучшему клану текущего сезона.")
        return
    key = await set_clan_season_prize(prize[:250])
    await message.answer(f"✅ Приз клана на сезон <b>{html.escape(key)}</b> сохранён: {html.escape(prize[:250])}")


async def _show_home(call: CallbackQuery) -> None:
    clan = await get_clan_for_user(call.from_user.id)
    if clan:
        members = await get_clan_members(int(clan["id"]))
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT COUNT(*) FROM clan_invites WHERE clan_id=? AND status='pending'", (clan["id"],)
            )
            pending_invites = int((await cur.fetchone())[0])
        text = _clan_text(clan, members, call.from_user.id)
        kb = _clan_keyboard(
            clan, members, call.from_user.id,
            can_invite=(len(members) + pending_invites < MAX_CLAN_MEMBERS),
        )
        if clan.get("avatar_file_id"):
            try:
                await call.message.answer_photo(clan["avatar_file_id"], caption=text, reply_markup=kb)
                return
            except TelegramAPIError:
                logging.exception("Не удалось показать аватар клана #%s", clan["id"])
        await _edit_or_send(call, text, kb)
        return

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM clan_invites WHERE target_user_id=? AND status='pending'", (call.from_user.id,))
        invite_count = int((await cur.fetchone())[0])
    text = (
        "🛡 <b>Кланы Aki faceit</b>\n\n"
        "Создай собственный клан или вступи по приглашению.\n"
        f"Максимальный состав — <b>{MAX_CLAN_MEMBERS} игроков</b>.\n"
        "В турнирах 2v2, 4v4 и 5v5 капитан сможет выбрать основу и запасных из состава клана."
    )
    rows = [[InlineKeyboardButton(text="➕ Создать клан", callback_data="clan:create")]]
    rows.append([InlineKeyboardButton(text="🔎 Поиск клана", callback_data="clan:browse:0")])
    rows.append([InlineKeyboardButton(text="🏆 Рейтинг кланов", callback_data="clan:rating")])
    rows.append([InlineKeyboardButton(text=f"📨 Приглашения ({invite_count})", callback_data="clan:inbox")])
    rows.append([InlineKeyboardButton(text="⬅️ В меню", callback_data="play:back")])
    await _edit_or_send(call, text, InlineKeyboardMarkup(inline_keyboard=rows))


async def _edit_or_send(call: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    try:
        if call.message.photo:
            await call.message.edit_caption(caption=text, reply_markup=kb)
        else:
            await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        await call.message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "menu:clans")
async def clan_home(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await _show_home(call)
    await call.answer()


@router.callback_query(F.data == "clan:home")
async def clan_home_refresh(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await _show_home(call)
    await call.answer()


@router.callback_query(F.data == "clan:create")
async def clan_create_start(call: CallbackQuery, state: FSMContext):
    if await get_clan_for_user(call.from_user.id):
        await call.answer("Ты уже состоишь в клане", show_alert=True)
        return
    await state.clear()
    await state.set_state(ClanFlow.create_name)
    await call.message.answer("Введи название клана (2–16 символов):")
    await call.answer()


@router.message(ClanFlow.create_name, F.text)
async def clan_create_name(message: Message, state: FSMContext):
    name = message.text.strip()
    if not 2 <= len(name) <= 16 or "\n" in name:
        await message.answer("Название должно быть длиной 2–16 символов.")
        return
    await state.update_data(clan_name=name)
    await state.set_state(ClanFlow.create_tag)
    await message.answer("Введи тег клана (1–5 латинских букв или цифр, например AKI):")


@router.message(ClanFlow.create_tag, F.text)
async def clan_create_tag(message: Message, state: FSMContext):
    tag = message.text.strip()
    if not 1 <= len(tag) <= 5 or not tag.isascii() or not tag.isalnum():
        await message.answer("Тег должен содержать 1–5 латинских букв или цифр без пробелов.")
        return
    await state.update_data(clan_tag=tag)
    await state.set_state(ClanFlow.create_avatar)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Пропустить", callback_data="clan:avatar:skip")],
        [InlineKeyboardButton(text="Отмена", callback_data="clan:cancel")],
    ])
    await message.answer("Отправь фотографию для аватарки клана или нажми «Пропустить».", reply_markup=kb)


async def _finish_create(message: Message, state: FSMContext, avatar_file_id: str | None, user_id: int | None = None) -> None:
    data = await state.get_data()
    user_id = int(user_id or message.from_user.id)
    if not data.get("clan_name") or not data.get("clan_tag"):
        await state.clear()
        await message.answer("Создание клана прервано. Начни заново через меню «Кланы».")
        return
    now = int(time.time())
    try:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("SELECT 1 FROM players WHERE user_id=?", (user_id,))
            if not await cur.fetchone():
                await db.rollback()
                await state.clear()
                await message.answer("Сначала зарегистрируйся в Aki faceit через /start.")
                return
            cur = await db.execute("SELECT 1 FROM clan_members WHERE user_id=?", (user_id,))
            if await cur.fetchone():
                await db.rollback()
                await state.clear()
                await message.answer("Ты уже состоишь в клане.")
                return
            cur = await db.execute(
                "INSERT INTO clans(name,tag,owner_user_id,avatar_file_id,created_at) VALUES(?,?,?,?,?)",
                (data["clan_name"], data["clan_tag"], user_id, avatar_file_id, now),
            )
            clan_id = int(cur.lastrowid)
            await db.execute(
                "INSERT INTO clan_members(clan_id,user_id,role,joined_at) VALUES(?,?,'owner',?)",
                (clan_id, user_id, now),
            )
            await db.commit()
    except aiosqlite.IntegrityError:
        await message.answer("Такое название или тег уже заняты. Отмени создание и попробуй другой вариант.")
        return
    await state.clear()
    await message.answer("✅ Клан создан! Теперь можешь приглашать игроков по игровому ID.")
    # Покажем созданный клан отдельной карточкой.
    clan = await get_clan_for_user(user_id)
    members = await get_clan_members(clan_id)
    text = _clan_text(clan, members, user_id)
    kb = _clan_keyboard(clan, members, user_id)
    if avatar_file_id:
        await message.answer_photo(avatar_file_id, caption=text, reply_markup=kb)
    else:
        await message.answer(text, reply_markup=kb)


@router.message(ClanFlow.create_avatar, F.photo)
async def clan_create_avatar(message: Message, state: FSMContext):
    await _finish_create(message, state, message.photo[-1].file_id)


@router.callback_query(F.data == "clan:avatar:skip")
async def clan_create_avatar_skip(call: CallbackQuery, state: FSMContext):
    if await state.get_state() != ClanFlow.create_avatar.state:
        await call.answer("Этот шаг уже завершён", show_alert=True)
        return
    await _finish_create(call.message, state, None, user_id=call.from_user.id)
    await call.answer()


@router.callback_query(F.data == "clan:cancel")
async def clan_flow_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await _show_home(call)
    await call.answer("Отменено")


@router.callback_query(F.data == "clan:invite")
async def clan_invite_start(call: CallbackQuery, state: FSMContext):
    clan = await get_clan_for_user(call.from_user.id)
    if not clan or (int(clan["owner_user_id"]) != call.from_user.id and clan.get("role") != "coleader"):
        await call.answer("Приглашать игроков может капитан или солидер клана", show_alert=True)
        return
    members = await get_clan_members(int(clan["id"]))
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM clan_invites WHERE clan_id=? AND status='pending'", (clan["id"],)
        )
        pending_invites = int((await cur.fetchone())[0])
    if len(members) + pending_invites >= MAX_CLAN_MEMBERS:
        await call.answer("Все 10 мест уже заняты или зарезервированы приглашениями", show_alert=True)
        return
    await state.clear()
    await state.set_state(ClanFlow.invite_game_id)
    await state.update_data(clan_id=int(clan["id"]))
    await call.message.answer("Введи игровой ID игрока, которого хочешь пригласить в клан:")
    await call.answer()


@router.message(ClanFlow.invite_game_id, F.text)
async def clan_invite_send(message: Message, state: FSMContext):
    game_id = message.text.strip()
    if not is_valid_game_id(game_id):
        await message.answer("Некорректный игровой ID. Разрешены буквы, цифры, точка, дефис и подчёркивание (3–32 символа).")
        return
    data = await state.get_data()
    clan_id = int(data.get("clan_id", 0))
    clan = await get_clan_for_user(message.from_user.id)
    if not clan or int(clan["id"]) != clan_id or (int(clan["owner_user_id"]) != message.from_user.id and clan.get("role") != "coleader"):
        await state.clear()
        await message.answer("У тебя больше нет прав приглашать игроков в этот клан.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT user_id,nickname,game_id FROM players WHERE game_id=? COLLATE NOCASE", (game_id,))
        target = await cur.fetchone()
        if not target:
            await message.answer("Игрок с таким игровым ID не зарегистрирован в Aki faceit.")
            return
        target_id = int(target["user_id"])
        if target_id == message.from_user.id:
            await message.answer("Нельзя пригласить самого себя.")
            return
        cur = await db.execute("SELECT 1 FROM clan_members WHERE user_id=?", (target_id,))
        if await cur.fetchone():
            await message.answer("Этот игрок уже состоит в клане.")
            return
        cur = await db.execute("SELECT COUNT(*) FROM clan_members WHERE clan_id=?", (clan_id,))
        member_count = int((await cur.fetchone())[0])
        cur = await db.execute("SELECT COUNT(*) FROM clan_invites WHERE clan_id=? AND status='pending'", (clan_id,))
        pending_count = int((await cur.fetchone())[0])
        if member_count + pending_count >= MAX_CLAN_MEMBERS:
            await message.answer("Все 10 мест уже заняты или зарезервированы приглашениями.")
            return
        cur = await db.execute(
            "SELECT id FROM clan_invites WHERE clan_id=? AND target_user_id=? AND status='pending'",
            (clan_id, target_id),
        )
        if await cur.fetchone():
            await message.answer("Приглашение этому игроку уже отправлено.")
            return
        cur = await db.execute(
            "INSERT INTO clan_invites(clan_id,inviter_user_id,target_user_id,target_game_id,status,created_at) "
            "VALUES(?,?,?,?, 'pending',?)",
            (clan_id, message.from_user.id, target_id, target["game_id"], int(time.time())),
        )
        invite_id = int(cur.lastrowid)
        await db.commit()
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Принять", callback_data=f"claninvite:accept:{invite_id}"),
        InlineKeyboardButton(text="❌ Отклонить", callback_data=f"claninvite:reject:{invite_id}"),
    ]])
    try:
        await message.bot.send_message(
            target_id,
            f"🛡 <b>Приглашение в клан</b>\nКлан: <b>{html.escape(clan['name'])}</b> · <code>[{html.escape(clan['tag'])}]</code>\n"
            f"Капитан приглашает тебя. Принять приглашение?",
            reply_markup=kb,
        )
        await message.answer(f"✅ Приглашение отправлено игроку <b>{html.escape(target['nickname'])}</b> (<code>{html.escape(target['game_id'])}</code>).")
    except TelegramAPIError:
        await message.answer("Приглашение сохранено, но бот не смог написать игроку. Пусть он сначала откроет бота и нажмёт /start.")
    await state.clear()


@router.callback_query(F.data.regexp(r"^claninvite:(accept|reject):\d+$"))
async def clan_invite_response(call: CallbackQuery):
    _, action, raw_id = call.data.split(":")
    invite_id = int(raw_id)
    now = int(time.time())
    inviter_id = None
    clan_name = None
    result_text = ""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM clan_invites WHERE id=?", (invite_id,))
        invite = await cur.fetchone()
        if not invite or int(invite["target_user_id"]) != call.from_user.id:
            await db.rollback()
            await call.answer("Это приглашение предназначено другому игроку", show_alert=True)
            return
        if invite["status"] != "pending":
            await db.rollback()
            await call.answer("Приглашение уже обработано", show_alert=True)
            return
        inviter_id = int(invite["inviter_user_id"])
        cur = await db.execute("SELECT name,tag FROM clans WHERE id=?", (invite["clan_id"],))
        clan = await cur.fetchone()
        if not clan:
            await db.execute("UPDATE clan_invites SET status='cancelled',responded_at=? WHERE id=?", (now, invite_id))
            await db.commit()
            await call.answer("Клан уже не существует", show_alert=True)
            return
        clan_name = f"[{clan['tag']}] {clan['name']}"
        if action == "accept":
            cur = await db.execute("SELECT 1 FROM clan_members WHERE user_id=?", (call.from_user.id,))
            if await cur.fetchone():
                await db.execute(
                    "UPDATE clan_invites SET status='invalid',responded_at=? WHERE id=? AND status='pending'",
                    (now, invite_id),
                )
                await db.commit()
                await call.answer("Ты уже состоишь в другом клане. Приглашение закрыто.", show_alert=True)
                try:
                    await call.message.edit_text("Приглашение закрыто: ты уже состоишь в другом клане.")
                except TelegramBadRequest:
                    pass
                return
            cur = await db.execute("SELECT COUNT(*) FROM clan_members WHERE clan_id=?", (invite["clan_id"],))
            member_count = int((await cur.fetchone())[0])
            if member_count >= MAX_CLAN_MEMBERS:
                await db.execute(
                    "UPDATE clan_invites SET status='expired',responded_at=? WHERE id=? AND status='pending'",
                    (now, invite_id),
                )
                await db.commit()
                await call.answer("В этом клане уже 10 игроков. Приглашение закрыто.", show_alert=True)
                try:
                    await call.message.edit_text("Приглашение больше недействительно: клан заполнен.")
                except TelegramBadRequest:
                    pass
                return
            await db.execute(
                "INSERT INTO clan_members(clan_id,user_id,role,joined_at) VALUES(?,?,'member',?)",
                (invite["clan_id"], call.from_user.id, now),
            )
            result_text = f"✅ Ты вступил в клан <b>{html.escape(clan_name)}</b>."
            new_status = "accepted"
        else:
            result_text = f"❌ Ты отклонил приглашение в клан <b>{html.escape(clan_name)}</b>."
            new_status = "rejected"
        await db.execute("UPDATE clan_invites SET status=?,responded_at=? WHERE id=? AND status='pending'", (new_status, now, invite_id))
        await db.commit()
    try:
        await call.message.edit_text(result_text)
    except TelegramBadRequest:
        await call.message.answer(result_text)
    if inviter_id:
        try:
            await call.bot.send_message(inviter_id, f"Игрок {html.escape(call.from_user.full_name)} {('вступил в' if action == 'accept' else 'отклонил приглашение в')} клан <b>{html.escape(clan_name)}</b>.")
        except TelegramAPIError:
            pass
    await call.answer("Готово")


@router.callback_query(F.data == "clan:inbox")
async def clan_inbox(call: CallbackQuery):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT i.id,c.name,c.tag,i.created_at FROM clan_invites i JOIN clans c ON c.id=i.clan_id "
            "WHERE i.target_user_id=? AND i.status='pending' ORDER BY i.created_at DESC LIMIT 10",
            (call.from_user.id,),
        )
        rows = [dict(r) for r in await cur.fetchall()]
    lines = ["📨 <b>Приглашения в кланы</b>", ""]
    buttons = []
    for invite in rows:
        lines.append(f"🛡 <b>{html.escape(invite['name'])}</b> · <code>[{html.escape(invite['tag'])}]</code>")
        buttons.append([
            InlineKeyboardButton(text="✅ Принять", callback_data=f"claninvite:accept:{invite['id']}"),
            InlineKeyboardButton(text="❌ Отклонить", callback_data=f"claninvite:reject:{invite['id']}"),
        ])
    if not rows:
        lines.append("Новых приглашений нет.")
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="clan:home")])
    await _edit_or_send(call, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons))
    await call.answer()


@router.callback_query(F.data == "clan:members")
async def clan_members_manage(call: CallbackQuery):
    clan = await get_clan_for_user(call.from_user.id)
    if not clan or (int(clan["owner_user_id"]) != call.from_user.id and clan.get("role") != "coleader"):
        await call.answer("Нет доступа", show_alert=True)
        return
    members = await get_clan_members(int(clan["id"]))
    lines = [f"👥 <b>Участники [{html.escape(clan['tag'])}]</b>", "Капитан не удаляется из состава.", ""]
    buttons = []
    for member in members:
        uid = int(member["user_id"])
        lines.append(f"• {html.escape(member['nickname'])} — <code>{html.escape(member['game_id'])}</code>")
        if uid != call.from_user.id:
            buttons.append([InlineKeyboardButton(text=f"➖ {member['nickname'][:24]}", callback_data=f"clan:remove:{uid}")])
            if int(clan["owner_user_id"]) == call.from_user.id and member.get("role") != "coleader":
                buttons.append([InlineKeyboardButton(text=f"⭐ Сделать солидером: {member['nickname'][:20]}", callback_data=f"clan:role:{uid}:coleader")])
            elif int(clan["owner_user_id"]) == call.from_user.id and member.get("role") == "coleader":
                buttons.append([InlineKeyboardButton(text=f"↩️ Снять солидерство: {member['nickname'][:20]}", callback_data=f"clan:role:{uid}:member")])
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="clan:home")])
    await _edit_or_send(call, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons))
    await call.answer()




@router.callback_query(F.data.regexp(r"^clan:role:\d+:(coleader|member)$"))
async def clan_set_role(call: CallbackQuery):
    parts = call.data.split(":")
    target_id, role = int(parts[2]), parts[3]
    clan = await get_clan_for_user(call.from_user.id)
    if not clan or int(clan["owner_user_id"]) != call.from_user.id or target_id == call.from_user.id:
        await call.answer("Только капитан может назначать солидеров", show_alert=True)
        return
    members = await get_clan_members(int(clan["id"]))
    if not any(int(m["user_id"]) == target_id for m in members):
        await call.answer("Игрок не состоит в клане", show_alert=True)
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT COUNT(*) FROM clan_members WHERE clan_id=? AND role='coleader'", (clan["id"],))
        coleaders = int((await cur.fetchone())[0])
        if role == "coleader" and coleaders >= 2:
            await db.rollback()
            await call.answer("Можно назначить максимум двух солидеров", show_alert=True)
            return
        await db.execute("UPDATE clan_members SET role=? WHERE clan_id=? AND user_id=?", (role, clan["id"], target_id))
        await db.commit()
    await call.answer("Роль обновлена")
    members = await get_clan_members(int(clan["id"]))
    await _edit_or_send(call, _clan_text(clan, members, call.from_user.id), _clan_keyboard(clan, members, call.from_user.id))


@router.callback_query(F.data == "clan:rating")
async def clan_rating(call: CallbackQuery):
    rows=await clan_points_top(10)
    lines=["🏆 <b>Рейтинг кланов текущего сезона</b>","", "За победу в матче: +3 · за поражение: −2 · за победу в турнире: +5", ""]
    medals=("🥇","🥈","🥉")
    buttons=[]
    for i,r in enumerate(rows,1):
        clan_id,name,tag,avatar,points,members=r
        lines.append(f"{medals[i-1] if i<=3 else str(i)+'.'} <b>[{html.escape(tag)}] {html.escape(name)}</b> · <b>{points}</b> очков")
        buttons.append([InlineKeyboardButton(text=f"🛡 [{tag}] {name}",callback_data=f"clan:view:{clan_id}")])
    if not rows: lines.append("Пока нет кланов с турнирными очками.")
    buttons.append([InlineKeyboardButton(text="⬅️ Назад",callback_data="clan:home")])
    await _edit_or_send(call,"\n".join(lines),InlineKeyboardMarkup(inline_keyboard=buttons)); await call.answer()


@router.callback_query(F.data.regexp(r"^clan:browse:\d+$"))
async def clan_browse(call: CallbackQuery):
    page = max(0, int(call.data.split(":")[2]))
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT c.id,c.name,c.tag,c.avatar_file_id,COUNT(cm.user_id) members FROM clans c LEFT JOIN clan_members cm ON cm.clan_id=c.id GROUP BY c.id ORDER BY c.name COLLATE NOCASE LIMIT 10 OFFSET ?", (page*10,))
        rows = [dict(r) for r in await cur.fetchall()]
        cur = await db.execute("SELECT COUNT(*) FROM clans")
        total = int((await cur.fetchone())[0])
    buttons = [[InlineKeyboardButton(text=f"🛡 [{r['tag']}] {r['name']} · {r['members']}/10", callback_data=f"clan:view:{r['id']}")] for r in rows]
    nav=[]
    if page: nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"clan:browse:{page-1}"))
    if (page+1)*10 < total: nav.append(InlineKeyboardButton(text="➡️", callback_data=f"clan:browse:{page+1}"))
    if nav: buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="clan:home")])
    await _edit_or_send(call, "🔎 <b>Поиск кланов</b>\nВыбери клан, чтобы посмотреть его состав.", InlineKeyboardMarkup(inline_keyboard=buttons))
    await call.answer()


@router.callback_query(F.data.regexp(r"^clan:view:\d+$"))
async def clan_view_public(call: CallbackQuery):
    clan_id=int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory=aiosqlite.Row
        cur=await db.execute("SELECT * FROM clans WHERE id=?",(clan_id,)); row=await cur.fetchone()
    if not row:
        await call.answer("Клан не найден",show_alert=True); return
    clan=dict(row); members=await get_clan_members(clan_id)
    lines=[f"🛡 <b>{html.escape(clan['name'])}</b> · <code>[{html.escape(clan['tag'])}]</code>",f"Состав: {len(members)}/10","", "<b>Игроки:</b>"]
    buttons=[]
    for m in members:
        role="👑" if m['role']=='owner' else "⭐" if m['role']=='coleader' else "👤"
        lines.append(f"{role} {html.escape(m['nickname'])} · <code>{html.escape(m['game_id'])}</code>")
        buttons.append([InlineKeyboardButton(text=f"👤 {m['nickname'][:28]}",callback_data=f"clan:profile:{int(m['user_id'])}:{clan_id}")])
    buttons.append([InlineKeyboardButton(text="⬅️ К списку кланов",callback_data="clan:browse:0")])
    kb=InlineKeyboardMarkup(inline_keyboard=buttons)
    if clan.get('avatar_file_id'):
        await call.message.answer_photo(clan['avatar_file_id'],caption="\n".join(lines),reply_markup=kb)
    else:
        await call.message.answer("\n".join(lines),reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.regexp(r"^clan:profile:\d+:\d+$"))
async def clan_member_public_profile(call: CallbackQuery):
    _, _, raw_uid, raw_clan_id = call.data.split(":")
    uid, clan_id = int(raw_uid), int(raw_clan_id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur=await db.execute("SELECT nickname,game_id,elo,matches_played,wins,kills,deaths FROM players WHERE user_id=?",(uid,)); row=await cur.fetchone()
    if not row:
        await call.answer("Профиль не найден",show_alert=True); return
    nick,gid,elo,played,wins,kills,deaths=row
    winrate=round((int(wins or 0)/int(played or 1))*100)
    text=(f"👤 <b>{html.escape(nick)}</b>\nИгровой ID: <code>{html.escape(gid)}</code>\n"
          f"ELO: <b>{elo}</b> · Матчи: <b>{played}</b> · Победы: <b>{wins}</b> ({winrate}%)\n"
          f"K/D: <b>{kills}/{deaths}</b>")
    back_kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Назад к клану",callback_data=f"clan:view:{clan_id}")]])
    if build_profile_image is not None:
        try:
            result=await build_profile_image(call.bot, uid)
            if result:
                image, data=result
                caption=(f"👤 <b>{html.escape(str(data.get('nickname') or nick))}</b> · профиль участника клана\n"
                         f"ELO: <b>{int(data.get('elo') or elo)}</b> · Матчи: <b>{int(data.get('played') or played)}</b> · "
                         f"Победы: <b>{int(data.get('wins') or wins)}</b>")
                await call.message.answer_photo(BufferedInputFile(image, filename=f"clan_player_{uid}.jpg"), caption=caption, reply_markup=back_kb)
                await call.answer()
                return
        except Exception:
            logging.exception("Не удалось построить карточку профиля игрока %s из клана", uid)
    await call.message.answer(text,reply_markup=back_kb)
    await call.answer()


@router.callback_query(F.data.regexp(r"^clan:remove:\d+$"))
async def clan_remove_member(call: CallbackQuery):
    target_id = int(call.data.split(":")[2])
    clan = await get_clan_for_user(call.from_user.id)
    if not clan or int(clan["owner_user_id"]) != call.from_user.id or target_id == call.from_user.id:
        await call.answer("Нет доступа", show_alert=True)
        return
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("DELETE FROM clan_members WHERE clan_id=? AND user_id=?", (clan["id"], target_id))
        await db.commit()
    if cur.rowcount:
        try:
            await call.bot.send_message(target_id, f"Тебя исключили из клана <b>{html.escape(clan['name'])}</b>.")
        except TelegramAPIError:
            pass
    await call.answer("Участник удалён" if cur.rowcount else "Игрок не найден")
    members = await get_clan_members(int(clan["id"]))
    lines = [f"👥 <b>Участники [{html.escape(clan['tag'])}]</b>", "Капитан не удаляется из состава.", ""]
    buttons = []
    for member in members:
        uid = int(member["user_id"])
        lines.append(f"• {html.escape(member['nickname'])} — <code>{html.escape(member['game_id'])}</code>")
        if uid != call.from_user.id:
            buttons.append([InlineKeyboardButton(text=f"➖ {member['nickname'][:24]}", callback_data=f"clan:remove:{uid}")])
            if int(clan["owner_user_id"]) == call.from_user.id and member.get("role") != "coleader":
                buttons.append([InlineKeyboardButton(text=f"⭐ Сделать солидером: {member['nickname'][:20]}", callback_data=f"clan:role:{uid}:coleader")])
            elif int(clan["owner_user_id"]) == call.from_user.id and member.get("role") == "coleader":
                buttons.append([InlineKeyboardButton(text=f"↩️ Снять солидерство: {member['nickname'][:20]}", callback_data=f"clan:role:{uid}:member")])
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data="clan:home")])
    await _edit_or_send(call, "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data == "clan:leave")
async def clan_leave(call: CallbackQuery):
    clan = await get_clan_for_user(call.from_user.id)
    if not clan:
        await call.answer("Ты не состоишь в клане", show_alert=True)
        return
    if int(clan["owner_user_id"]) == call.from_user.id:
        await call.answer("Капитан не может покинуть клан. Расформируй его или сначала передай капитанство.", show_alert=True)
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM clan_members WHERE clan_id=? AND user_id=?", (clan["id"], call.from_user.id))
        await db.commit()
    await call.answer("Ты покинул клан")
    await _show_home(call)


@router.callback_query(F.data == "clan:disband")
async def clan_disband_prompt(call: CallbackQuery):
    clan = await get_clan_for_user(call.from_user.id)
    if not clan or int(clan["owner_user_id"]) != call.from_user.id:
        await call.answer("Нет доступа", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Да, расформировать", callback_data="clan:disband:confirm")],
        [InlineKeyboardButton(text="Отмена", callback_data="clan:home")],
    ])
    await _edit_or_send(call, f"Точно расформировать клан <b>{html.escape(clan['name'])}</b>? Все участники будут исключены.", kb)
    await call.answer()


@router.callback_query(F.data == "clan:disband:confirm")
async def clan_disband_confirm(call: CallbackQuery):
    clan = await get_clan_for_user(call.from_user.id)
    if not clan or int(clan["owner_user_id"]) != call.from_user.id:
        await call.answer("Нет доступа", show_alert=True)
        return
    members = await get_clan_members(int(clan["id"]))
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute("UPDATE clan_invites SET status='cancelled',responded_at=? WHERE clan_id=? AND status='pending'", (int(time.time()), clan["id"]))
        await db.execute("DELETE FROM clan_members WHERE clan_id=?", (clan["id"],))
        await db.execute("DELETE FROM clans WHERE id=?", (clan["id"],))
        await db.commit()
    for member in members:
        uid = int(member["user_id"])
        if uid != call.from_user.id:
            try:
                await call.bot.send_message(uid, f"Клан <b>{html.escape(clan['name'])}</b> расформирован капитаном.")
            except TelegramAPIError:
                pass
    await call.answer("Клан расформирован")
    await _show_home(call)

