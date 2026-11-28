"""Турниры Aki faceit: создание администратором, заявки команд и single-elimination сетка."""
from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import math
import os
import random
import re
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import aiosqlite
from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message, FSInputFile, BufferedInputFile

import admin
import clans
import features
import i18n
from i18n import t
from shop import DB_PATH
from match_rules import side_score_to_team_score as _shared_side_score_to_team_score

router = Router()
_ready_tasks: dict[int, asyncio.Task] = {}
_match_launch_locks: dict[int, asyncio.Lock] = {}
READY_SECONDS = 300


def _match_launch_lock(match_id: int) -> asyncio.Lock:
    """Serializes game launch against tournament cancellation for this bracket match."""
    return _match_launch_locks.setdefault(int(match_id), asyncio.Lock())


class TournamentFlow(StatesGroup):
    title = State()
    mode = State()
    limit = State()
    prize = State()
    schedule = State()
    prize1 = State()
    prize2 = State()
    prize3 = State()
    series_format = State()
    match_score = State()
    match_stats = State()
    team_register = State()  # legacy state retained for sessions created before upgrade
    roster_captain = State()
    roster_starters = State()
    roster_substitutes = State()
    result = State()


async def init_db() -> None:
    # The clan tables are also needed by tournament registration. Safe to call twice.
    await clans.init_db()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS tournaments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            mode_size INTEGER NOT NULL,
            max_teams INTEGER NOT NULL,
            prize TEXT NOT NULL DEFAULT '—',
            schedule TEXT NOT NULL DEFAULT 'Будет объявлено',
            status TEXT NOT NULL DEFAULT 'open',
            created_by INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            started_at INTEGER NOT NULL DEFAULT 0,
            finished_at INTEGER NOT NULL DEFAULT 0,
            event_at_ts INTEGER NOT NULL DEFAULT 0,
            prize_fund TEXT NOT NULL DEFAULT '',
            prize_1 TEXT NOT NULL DEFAULT '',
            prize_2 TEXT NOT NULL DEFAULT '',
            prize_3 TEXT NOT NULL DEFAULT '',
            series_format TEXT NOT NULL DEFAULT 'bo1'
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS tournament_teams (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tournament_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            members_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            seed INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            clan_id INTEGER,
            clan_tag TEXT NOT NULL DEFAULT '',
            captain_user_id INTEGER,
            starters_json TEXT NOT NULL DEFAULT '[]',
            substitutes_json TEXT NOT NULL DEFAULT '[]',
            avatar_file_id TEXT,
            UNIQUE(tournament_id,name)
        )""")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_tournament_teams ON tournament_teams(tournament_id,status)")
        cur = await db.execute("PRAGMA table_info(tournaments)")
        tournament_cols = {r[1] for r in await cur.fetchall()}
        if "champion_team_id" not in tournament_cols:
            await db.execute("ALTER TABLE tournaments ADD COLUMN champion_team_id INTEGER")
        if "champion_notified_at" not in tournament_cols:
            await db.execute("ALTER TABLE tournaments ADD COLUMN champion_notified_at INTEGER NOT NULL DEFAULT 0")
        if "launch_notified_at" not in tournament_cols:
            await db.execute("ALTER TABLE tournaments ADD COLUMN launch_notified_at INTEGER NOT NULL DEFAULT 0")
        if "second_place_team_id" not in tournament_cols:
            await db.execute("ALTER TABLE tournaments ADD COLUMN second_place_team_id INTEGER")
        if "third_place_team_id" not in tournament_cols:
            await db.execute("ALTER TABLE tournaments ADD COLUMN third_place_team_id INTEGER")
        if "mvp_user_id" not in tournament_cols:
            await db.execute("ALTER TABLE tournaments ADD COLUMN mvp_user_id INTEGER")
        if "bracket_created_at" not in tournament_cols:
            await db.execute("ALTER TABLE tournaments ADD COLUMN bracket_created_at INTEGER NOT NULL DEFAULT 0")
        for col, ddl in (
            ("event_at_ts", "INTEGER NOT NULL DEFAULT 0"),
            ("prize_fund", "TEXT NOT NULL DEFAULT ''"),
            ("prize_1", "TEXT NOT NULL DEFAULT ''"),
            ("prize_2", "TEXT NOT NULL DEFAULT ''"),
            ("prize_3", "TEXT NOT NULL DEFAULT ''"),
            ("series_format", "TEXT NOT NULL DEFAULT 'bo1'"),
        ):
            if col not in tournament_cols:
                await db.execute(f"ALTER TABLE tournaments ADD COLUMN {col} {ddl}")
        cur = await db.execute("PRAGMA table_info(tournament_teams)")
        team_cols = {r[1] for r in await cur.fetchall()}
        for col, ddl in (
            ("clan_id", "INTEGER"),
            ("clan_tag", "TEXT NOT NULL DEFAULT ''"),
            ("captain_user_id", "INTEGER"),
            ("starters_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("substitutes_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("avatar_file_id", "TEXT"),
        ):
            if col not in team_cols:
                await db.execute(f"ALTER TABLE tournament_teams ADD COLUMN {col} {ddl}")

        # В старой схеме имя команды было уникальным внутри турнира. Для 1v1
        # это ломало регистрацию двух разных игроков с одинаковым ником:
        # по правилам одиночного турнира название команды должно быть ником.
        # Пересоздаём только таблицу заявок, сохраняя все ID и строки сетки.
        cur = await db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tournament_teams'")
        create_sql_row = await cur.fetchone()
        normalized_sql = " ".join(str(create_sql_row[0] or "").upper().split()) if create_sql_row else ""
        if "UNIQUE (TOURNAMENT_ID, NAME)" in normalized_sql or "UNIQUE(TOURNAMENT_ID,NAME)" in normalized_sql:
            await db.execute("ALTER TABLE tournament_teams RENAME TO tournament_teams_legacy")
            await db.execute("""CREATE TABLE tournament_teams (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tournament_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                members_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                seed INTEGER NOT NULL DEFAULT 0,
                created_at INTEGER NOT NULL,
                clan_id INTEGER,
                clan_tag TEXT NOT NULL DEFAULT '',
                captain_user_id INTEGER,
                starters_json TEXT NOT NULL DEFAULT '[]',
                substitutes_json TEXT NOT NULL DEFAULT '[]',
                avatar_file_id TEXT
            )""")
            await db.execute(
                "INSERT INTO tournament_teams(id,tournament_id,name,members_json,status,seed,created_at,clan_id,clan_tag,"
                "captain_user_id,starters_json,substitutes_json,avatar_file_id) "
                "SELECT id,tournament_id,name,members_json,status,seed,created_at,clan_id,clan_tag,"
                "captain_user_id,starters_json,substitutes_json,avatar_file_id FROM tournament_teams_legacy"
            )
            await db.execute("DROP TABLE tournament_teams_legacy")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_tournament_teams ON tournament_teams(tournament_id,status)")

        await db.execute("""CREATE TABLE IF NOT EXISTS tournament_matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tournament_id INTEGER NOT NULL,
            round_no INTEGER NOT NULL,
            match_no INTEGER NOT NULL,
            team_a_id INTEGER,
            team_b_id INTEGER,
            winner_team_id INTEGER,
            score_a INTEGER,
            score_b INTEGER,
            status TEXT NOT NULL DEFAULT 'waiting',
            match_kind TEXT NOT NULL DEFAULT 'main',
            best_of INTEGER NOT NULL DEFAULT 1,
            game_no INTEGER NOT NULL DEFAULT 1,
            wins_a INTEGER NOT NULL DEFAULT 0,
            wins_b INTEGER NOT NULL DEFAULT 0,
            ready_deadline INTEGER NOT NULL DEFAULT 0,
            ready_json TEXT NOT NULL DEFAULT '{}',
            game_match_id INTEGER,
            host_id INTEGER,
            side1 TEXT NOT NULL DEFAULT 'CT',
            UNIQUE(tournament_id,round_no,match_no)
        )""")
        match_cols = {r[1] for r in await (await db.execute("PRAGMA table_info(tournament_matches)")).fetchall()}
        for col, ddl in (
            ("match_kind", "TEXT NOT NULL DEFAULT 'main'"),
            ("best_of", "INTEGER NOT NULL DEFAULT 1"),
            ("game_no", "INTEGER NOT NULL DEFAULT 1"),
            ("wins_a", "INTEGER NOT NULL DEFAULT 0"),
            ("wins_b", "INTEGER NOT NULL DEFAULT 0"),
            ("ready_deadline", "INTEGER NOT NULL DEFAULT 0"),
            ("ready_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("game_match_id", "INTEGER"),
            ("host_id", "INTEGER"),
            ("side1", "TEXT NOT NULL DEFAULT 'CT'"),
            ("maps_json", "TEXT NOT NULL DEFAULT '[]'"),
        ):
            if col not in match_cols:
                await db.execute(f"ALTER TABLE tournament_matches ADD COLUMN {col} {ddl}")
        await db.execute("""CREATE TABLE IF NOT EXISTS tournament_match_games (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tournament_match_id INTEGER NOT NULL,
            game_no INTEGER NOT NULL,
            game_match_id INTEGER,
            map_key TEXT NOT NULL DEFAULT '',
            side1 TEXT NOT NULL DEFAULT 'CT',
            host_id INTEGER,
            photo_id TEXT,
            status TEXT NOT NULL DEFAULT 'playing',
            ct_score INTEGER,
            t_score INTEGER,
            score_a INTEGER,
            score_b INTEGER,
            winner_team_id INTEGER,
            created_at INTEGER NOT NULL,
            reviewed_at INTEGER NOT NULL DEFAULT 0,
            reviewed_by INTEGER NOT NULL DEFAULT 0,
            UNIQUE(tournament_match_id, game_no)
        )""")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_tournament_games_match ON tournament_match_games(tournament_match_id,game_no)")
        await db.execute("""CREATE TABLE IF NOT EXISTS tournament_player_stats (
            tournament_id INTEGER NOT NULL,
            tournament_match_id INTEGER NOT NULL,
            game_no INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            nickname TEXT NOT NULL,
            kills INTEGER NOT NULL DEFAULT 0,
            deaths INTEGER NOT NULL DEFAULT 0,
            assists INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            PRIMARY KEY(tournament_match_id,game_no,user_id)
        )""")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_tournament_stats_player ON tournament_player_stats(tournament_id,user_id)")

        # A clan may register only once in the same tournament. Older versions
        # had no clan_id uniqueness constraint, so safely keep the oldest approved
        # entry (or oldest pending entry) and close duplicate active applications.
        cur = await db.execute(
            "SELECT tournament_id,clan_id FROM tournament_teams "
            "WHERE clan_id IS NOT NULL AND status IN ('pending','approved') "
            "GROUP BY tournament_id,clan_id HAVING COUNT(*)>1"
        )
        duplicate_clans = await cur.fetchall()
        for tournament_id, clan_id in duplicate_clans:
            cur = await db.execute(
                "SELECT id FROM tournament_teams WHERE tournament_id=? AND clan_id=? "
                "AND status IN ('pending','approved') "
                "ORDER BY CASE status WHEN 'approved' THEN 0 ELSE 1 END,created_at,id",
                (int(tournament_id), int(clan_id)),
            )
            duplicate_ids = [int(row[0]) for row in await cur.fetchall()]
            for duplicate_id in duplicate_ids[1:]:
                await db.execute(
                    "UPDATE tournament_teams SET status='rejected' WHERE id=? AND status IN ('pending','approved')",
                    (duplicate_id,),
                )
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_tournament_one_active_clan "
            "ON tournament_teams(tournament_id,clan_id) "
            "WHERE clan_id IS NOT NULL AND status IN ('pending','approved')"
        )
        await db.commit()


def _mode_name(size: int) -> str:
    return f"{size}v{size}"


def side_score_to_team_score(mode_size: int, team_a_start_side: str, ct_score: int, t_score: int) -> tuple[int, int, bool, str]:
    """Совместимый интерфейс: использует единые правила также для обычных лобби."""
    return _shared_side_score_to_team_score(
        mode_size, team_a_start_side, ct_score, t_score, require_finished_score=True
    )


def _status_name(status: str) -> str:
    return {
        "open": "Регистрация открыта",
        "ongoing": "Идёт",
        "ready": "Сетка готова · ожидает запуска",
        "completed": "Завершён",
        "cancelled": "Отменён",
    }.get(str(status), str(status))


async def _get_tournament(tid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM tournaments WHERE id=?", (tid,))
        row = await cur.fetchone()
        return dict(row) if row else None


async def _teams(tid: int, status: str | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        if status:
            cur = await db.execute("SELECT * FROM tournament_teams WHERE tournament_id=? AND status=? ORDER BY seed,id", (tid, status))
        else:
            cur = await db.execute("SELECT * FROM tournament_teams WHERE tournament_id=? ORDER BY status,seed,id", (tid,))
        return [dict(r) for r in await cur.fetchall()]


async def _close_pending_tournament_applications(bot, tid: int) -> int:
    """Закрывает не одобренные заявки при фактическом старте турнира."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT title FROM tournaments WHERE id=?", (tid,))
        tr = await cur.fetchone()
        if not tr:
            return 0
        title = str(tr[0])
        cur = await db.execute(
            "SELECT members_json FROM tournament_teams WHERE tournament_id=? AND status='pending'", (tid,)
        )
        rows = [r[0] for r in await cur.fetchall()]
        cur = await db.execute(
            "UPDATE tournament_teams SET status='closed' WHERE tournament_id=? AND status='pending'", (tid,)
        )
        closed_count = int(cur.rowcount)
        await db.commit()
    if bot is not None and closed_count:
        recipients: set[int] = set()
        for raw in rows:
            try:
                recipients.update(int(uid) for uid in json.loads(raw))
            except (TypeError, ValueError, json.JSONDecodeError):
                logging.warning("Invalid pending tournament roster in tournament #%s", tid)
        text = (
            f"ℹ️ Регистрация на турнир <b>{html.escape(title)}</b> закрыта.\n"
            "Твоя заявка не была одобрена до формирования сетки и не участвует в этом турнире."
        )
        for uid in sorted(recipients):
            try:
                await features.notify(bot, uid, "tournaments", text)
            except Exception:
                logging.exception("Не удалось уведомить игрока %s о закрытии заявки турнира #%s", uid, tid)
    return closed_count


async def _notify_tournament_teams(bot, tid: int, text: str, statuses: tuple[str, ...] = ("approved",)) -> None:
    placeholders = ",".join("?" for _ in statuses)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            f"SELECT members_json FROM tournament_teams WHERE tournament_id=? AND status IN ({placeholders})",
            (tid, *statuses),
        )
        rows = await cur.fetchall()
    recipients = set()
    for (raw,) in rows:
        try:
            recipients.update(int(uid) for uid in json.loads(raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            logging.warning("Invalid tournament members_json for tournament #%s", tid)
    for uid in sorted(recipients):
        await features.notify(bot, uid, "tournaments", text)


async def admin_home(bot, chat_id: int, message_id: int | None = None):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id,title,status,mode_size FROM tournaments ORDER BY id DESC LIMIT 20")
        rows = await cur.fetchall()
    lines = ["🏆 <b>Турниры Aki faceit</b>", "Создавай турниры, проверяй заявки и веди сетку.", ""]
    buttons = []
    for tid, title, status, mode in rows:
        lines.append(f"#{tid} · {html.escape(title)} · {_mode_name(mode)} · {_status_name(status)}")
        buttons.append([InlineKeyboardButton(text=f"#{tid} · {title[:28]}", callback_data=f"tadmin:open:{tid}")])
    if not rows:
        lines.append("Турниров пока нет.")
    buttons.insert(0, [InlineKeyboardButton(text="➕ Создать турнир", callback_data="tadmin:create")])
    buttons.append([InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="tadmin:back")])
    kb = InlineKeyboardMarkup(inline_keyboard=buttons)
    text = "\n".join(lines)
    if message_id:
        try:
            await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=kb)
            return
        except TelegramAPIError:
            pass
    await bot.send_message(chat_id, text, reply_markup=kb)


@router.callback_query(F.data == "adm:tournaments")
async def admin_tournaments(call: CallbackQuery, state: FSMContext):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await admin_home(call.bot, call.message.chat.id, call.message.message_id)
    await call.answer()


@router.callback_query(F.data == "tadmin:back")
async def admin_back(call: CallbackQuery, state: FSMContext):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await admin.edit(call.bot, call.message.chat.id, call.message.message_id,
                     admin.panel_text(call.from_user.id), admin.panel_kb(call.from_user.id))
    await call.answer()


@router.callback_query(F.data == "tadmin:create")
async def create_start(call: CallbackQuery, state: FSMContext):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    await state.clear()
    await state.set_state(TournamentFlow.title)
    await call.message.answer("Введи название турнира (2–40 символов):")
    await call.answer()


@router.message(TournamentFlow.title, F.text)
async def create_title(message: Message, state: FSMContext):
    title = message.text.strip()
    if not 2 <= len(title) <= 40:
        await message.answer("Название должно быть от 2 до 40 символов.")
        return
    await state.update_data(title=title)
    await state.set_state(TournamentFlow.schedule)
    await message.answer("Введи дату и время турнира по Москве в формате <code>ДД.ММ.ГГГГ ЧЧ:ММ</code>. Например: <code>05.12.2026 18:00</code>")


@router.callback_query(F.data.regexp(r"^tadmin:mode:(2|4|5)$"))
async def choose_mode(call: CallbackQuery, state: FSMContext):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    if await state.get_state() != TournamentFlow.mode.state:
        await call.answer("Сначала начни создание турнира заново.", show_alert=True)
        return
    await state.update_data(mode=int(call.data.split(":")[2]))
    await state.set_state(TournamentFlow.limit)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="2 команды", callback_data="tadmin:limit:2"), InlineKeyboardButton(text="4 команды", callback_data="tadmin:limit:4")],
        [InlineKeyboardButton(text="8 команд", callback_data="tadmin:limit:8"), InlineKeyboardButton(text="16 команд", callback_data="tadmin:limit:16")],
    ])
    await call.message.answer("Сколько команд максимум принять?", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.regexp(r"^tadmin:limit:(2|4|8|16)$"))
async def choose_limit(call: CallbackQuery, state: FSMContext):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    if await state.get_state() != TournamentFlow.limit.state:
        await call.answer("Сначала выбери режим турнира.", show_alert=True)
        return
    await state.update_data(max_teams=int(call.data.split(":")[2]))
    data = await state.get_data()
    fmt = str(data.get("series_format") or "bo1").lower()
    if fmt not in ("bo1", "bo3"):
        await call.answer("Сначала выбери формат BO1 или BO3. Финал автоматически играется BO5.", show_alert=True)
        return
    now = int(time.time())
    prize_fund = str(data.get("prize_fund", "—"))
    prizes = " | ".join((data.get("prize_1", "—"), data.get("prize_2", "—"), data.get("prize_3", "—")))
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO tournaments(title,mode_size,max_teams,prize,schedule,status,created_by,created_at,event_at_ts,prize_fund,prize_1,prize_2,prize_3,series_format) "
            "VALUES(?,?,?,?,?,'open',?,?,?,?,?,?,?,?)",
            (data["title"], data["mode"], data["max_teams"], prize_fund, data["schedule"],
             call.from_user.id, now, int(data["event_at_ts"]), prize_fund,
             data.get("prize_1", "—"), data.get("prize_2", "—"), data.get("prize_3", "—"), fmt),
        )
        tid = int(cur.lastrowid)
        await db.commit()
    await state.clear()
    final_text = (
        f"✅ Турнир <b>#{tid} {html.escape(data['title'])}</b> создан; регистрация открыта.\n"
        f"Режим: {_mode_name(int(data['mode']))} · лимит: {data['max_teams']} команд\n"
        f"Дата: {html.escape(data['schedule'])}\nФормат матчей: {fmt.upper()} · финал BO5\n"
        f"Фонд: {html.escape(prize_fund)}\n🥇 {html.escape(data.get('prize_1','—'))} · "
        f"🥈 {html.escape(data.get('prize_2','—'))} · 🥉 {html.escape(data.get('prize_3','—'))}"
    )
    await call.message.answer(final_text)
    await admin_home(call.bot, call.message.chat.id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id FROM players")
        ids = [int(r[0]) for r in await cur.fetchall()]
    notify_text = (f"🏆 <b>Открыта регистрация на турнир!</b>\n{html.escape(data['title'])} · {_mode_name(int(data['mode']))}\n"
                   f"Дата: {html.escape(data['schedule'])} · {fmt.upper()} (финал BO5)\nПризы: {html.escape(prizes)}")
    for uid in ids:
        try:
            await features.notify(call.bot, uid, "tournaments", notify_text)
        except Exception:
            logging.exception("Не удалось оповестить игрока %s о турнире #%s", uid, tid)
    await call.answer("Турнир создан; регистрация открыта.")


@router.message(TournamentFlow.schedule, F.text)
async def create_schedule(message: Message, state: FSMContext):
    if not admin.is_admin(message.from_user.id):
        await state.clear()
        return
    raw = (message.text or "").strip()
    try:
        local_dt = datetime.strptime(raw, "%d.%m.%Y %H:%M").replace(tzinfo=ZoneInfo("Europe/Moscow"))
        event_ts = int(local_dt.timestamp())
        if event_ts <= int(time.time()):
            raise ValueError("past")
    except ValueError:
        await message.answer("❌ Неверная дата или время. Нужен будущий момент в формате <code>ДД.ММ.ГГГГ ЧЧ:ММ</code> по Москве.")
        return
    await state.update_data(schedule=local_dt.strftime("%d.%m.%Y %H:%M MSK"), event_at_ts=event_ts)
    await state.set_state(TournamentFlow.prize)
    await message.answer("Введи общий призовой фонд (текстом, до 120 символов). Если нет — отправь <code>-</code>:")


@router.message(TournamentFlow.prize, F.text)
async def create_prize_fund(message: Message, state: FSMContext):
    if not admin.is_admin(message.from_user.id):
        await state.clear()
        return
    value = (message.text or "").strip()
    if len(value) > 120:
        await message.answer("Призовой фонд должен быть не длиннее 120 символов.")
        return
    await state.update_data(prize_fund="—" if value == "-" else value)
    await state.set_state(TournamentFlow.prize1)
    await message.answer("🥇 Введи приз за 1 место (до 120 символов), либо <code>-</code>:")


@router.message(TournamentFlow.prize1, F.text)
async def create_prize1(message: Message, state: FSMContext):
    if not admin.is_admin(message.from_user.id):
        await state.clear()
        return
    value = (message.text or "").strip()
    if len(value) > 120:
        await message.answer("Максимум 120 символов.")
        return
    await state.update_data(prize_1="—" if value == "-" else value)
    await state.set_state(TournamentFlow.prize2)
    await message.answer("🥈 Введи приз за 2 место, либо <code>-</code>:")


@router.message(TournamentFlow.prize2, F.text)
async def create_prize2(message: Message, state: FSMContext):
    if not admin.is_admin(message.from_user.id):
        await state.clear()
        return
    value = (message.text or "").strip()
    if len(value) > 120:
        await message.answer("Максимум 120 символов.")
        return
    await state.update_data(prize_2="—" if value == "-" else value)
    await state.set_state(TournamentFlow.prize3)
    await message.answer("🥉 Введи приз за 3 место, либо <code>-</code>:")


@router.message(TournamentFlow.prize3, F.text)
async def create_prize3(message: Message, state: FSMContext):
    if not admin.is_admin(message.from_user.id):
        await state.clear()
        return
    value = (message.text or "").strip()
    if len(value) > 120:
        await message.answer("Максимум 120 символов.")
        return
    await state.update_data(prize_3="—" if value == "-" else value)
    await state.set_state(TournamentFlow.series_format)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="BO1 · до одной победы", callback_data="tadmin:format:bo1")],
        [InlineKeyboardButton(text="BO3 · до двух побед", callback_data="tadmin:format:bo3")],
    ])
    await message.answer("Выбери формат матчей. Финал автоматически играется BO5:", reply_markup=kb)


@router.callback_query(F.data.regexp(r"^tadmin:format:(bo1|bo3)$"))
async def choose_series_format(call: CallbackQuery, state: FSMContext):
    if not admin.is_admin(call.from_user.id) or await state.get_state() != TournamentFlow.series_format.state:
        await call.answer("Создание турнира устарело", show_alert=True)
        return
    fmt = call.data.split(":")[2]
    await state.update_data(series_format=fmt)
    await state.set_state(TournamentFlow.mode)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="2v2 · Союзники", callback_data="tadmin:mode:2")],
        [InlineKeyboardButton(text="4v4 · Соревновательный", callback_data="tadmin:mode:4"), InlineKeyboardButton(text="5v5 · Соревновательный", callback_data="tadmin:mode:5")],
    ])
    await call.message.answer(f"Формат {fmt.upper()} выбран. Теперь выбери режим турнира:", reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.regexp(r"^tadmin:open:\d+$"))
async def admin_open_tournament(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    tid = int(call.data.split(":")[2])
    tr = await _get_tournament(tid)
    if not tr:
        await call.answer("Турнир не найден", show_alert=True)
        return
    teams = await _teams(tid)
    approved = sum(r["status"] == "approved" for r in teams)
    pending = sum(r["status"] == "pending" for r in teams)
    text = (f"🏆 <b>#{tid} {html.escape(tr['title'])}</b>\nРежим: {_mode_name(tr['mode_size'])}\n"
            f"Статус: {_status_name(tr['status'])}\nКоманды: {approved}/{tr['max_teams']} · заявок на проверке: {pending}\n"
            f"Приз: {html.escape(tr['prize'])}\nСтарт: {html.escape(tr['schedule'])}")
    rows = []
    if tr["status"] == "open":
        rows.append([InlineKeyboardButton(text="📨 Заявки команд", callback_data=f"tadmin:requests:{tid}")])
        rows.append([InlineKeyboardButton(text="🔀 Создать сетку", callback_data=f"tadmin:generate:{tid}")])
    if tr["status"] == "ready":
        rows.append([InlineKeyboardButton(text="🚀 Запустить турнир", callback_data=f"tadmin:start:{tid}")])
        rows.append([InlineKeyboardButton(text="⚔️ Проверить сетку", callback_data=f"tadmin:bracket:{tid}")])
    if tr["status"] == "ongoing":
        rows.append([InlineKeyboardButton(text="⚔️ Матчи сетки", callback_data=f"tadmin:bracket:{tid}")])
        if not int(tr.get("launch_notified_at", 0) or 0):
            rows.append([InlineKeyboardButton(text="🚀 Запустить / объявить старт", callback_data=f"tadmin:start:{tid}")])
    if tr["status"] == "completed":
        rows.append([InlineKeyboardButton(text="⚔️ Итоговая сетка", callback_data=f"tadmin:bracket:{tid}")])
    if tr["status"] in ("ongoing", "ready", "open"):
        rows.append([InlineKeyboardButton(text="🚫 Отменить турнир", callback_data=f"tadmin:cancel:{tid}")])
    rows.append([InlineKeyboardButton(text="⬅️ К турнирам", callback_data="adm:tournaments")])
    await admin.edit(call.bot, call.message.chat.id, call.message.message_id, text, InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


async def _team_roster_admin_text(team: dict) -> str:
    try:
        members = [int(x) for x in json.loads(team["members_json"])]
        starters = [int(x) for x in json.loads(team.get("starters_json") or "[]")]
        substitutes = [int(x) for x in json.loads(team.get("substitutes_json") or "[]")]
    except (TypeError, ValueError, json.JSONDecodeError):
        members, starters, substitutes = [], [], []
    captain = int(team.get("captain_user_id") or (starters[0] if starters else 0))
    async with aiosqlite.connect(DB_PATH) as db:
        if members:
            marks = ",".join("?" for _ in members)
            cur = await db.execute(f"SELECT user_id,nickname,game_id FROM players WHERE user_id IN ({marks})", members)
            names = {int(uid): (str(nick), str(game_id)) for uid, nick, game_id in await cur.fetchall()}
        else:
            names = {}
    def label(uid: int) -> str:
        nick, game_id = names.get(uid, (f"Telegram {uid}", "—"))
        suffix = " · капитан" if uid == captain else ""
        return f"{html.escape(nick)} (<code>{html.escape(game_id)}</code>){suffix}"
    main_text = ", ".join(label(uid) for uid in starters) or "—"
    sub_text = ", ".join(label(uid) for uid in substitutes) or "—"
    return f"Основные: {main_text}\nЗапасные: {sub_text}"


@router.callback_query(F.data.regexp(r"^tadmin:requests:\d+$"))
async def admin_requests(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    tid = int(call.data.split(":")[2])
    rows = await _teams(tid, "pending")
    out = [f"📨 <b>Заявки турнира #{tid}</b>", ""]
    buttons = []
    for team in rows:
        import json
        ids = json.loads(team["members_json"])
        out.append(f"#{team['id']} · <b>{html.escape(team['name'])}</b>")
        out.append(await _team_roster_admin_text(team))
        buttons.append([InlineKeyboardButton(text=f"✅ {team['name'][:24]}", callback_data=f"tadmin:approve:{team['id']}"),
                        InlineKeyboardButton(text="❌", callback_data=f"tadmin:reject:{team['id']}")])
    if not rows:
        out.append("Новых заявок нет.")
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"tadmin:open:{tid}")])
    await admin.edit(call.bot, call.message.chat.id, call.message.message_id, "\n".join(out), InlineKeyboardMarkup(inline_keyboard=buttons))
    await call.answer()


@router.callback_query(F.data.regexp(r"^tadmin:(approve|reject):\d+$"))
async def admin_team_review(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    action, team_id = call.data.split(":")[1], int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM tournament_teams WHERE id=?", (team_id,))
        team = await cur.fetchone()
        if team is None or team["status"] != "pending":
            await db.rollback()
            await call.answer("Заявка уже обработана", show_alert=True)
            return
        cur = await db.execute("SELECT status,max_teams FROM tournaments WHERE id=?", (team["tournament_id"],))
        tr = await cur.fetchone()
        if action == "approve":
            cur = await db.execute("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=? AND status='approved'", (team["tournament_id"],))
            count = int((await cur.fetchone())[0])
            if not tr or tr[0] != "open" or count >= int(tr[1]):
                await db.rollback()
                await call.answer("Лимит команд достигнут или регистрация закрыта", show_alert=True)
                return
            cur = await db.execute("UPDATE tournament_teams SET status='approved' WHERE id=? AND status='pending'", (team_id,))
        else:
            cur = await db.execute("UPDATE tournament_teams SET status='rejected' WHERE id=? AND status='pending'", (team_id,))
        if cur.rowcount != 1:
            await db.rollback()
            await call.answer("Заявка уже обработана", show_alert=True)
            return
        await db.commit()
    import json
    ids = json.loads(team["members_json"])
    text = "✅ Заявка команды одобрена." if action == "approve" else "❌ Заявка команды отклонена."
    for uid in ids:
        await features.notify(call.bot, int(uid), "tournaments", text)
    await call.answer("Готово")
    await admin_requests_refresh(call, int(team["tournament_id"]))


async def admin_requests_refresh(call: CallbackQuery, tid: int):
    rows = await _teams(tid, "pending")
    out = [f"📨 <b>Заявки турнира #{tid}</b>", ""]
    buttons = []
    import json
    for team in rows:
        ids = json.loads(team["members_json"])
        out.append(f"#{team['id']} · <b>{html.escape(team['name'])}</b>")
        out.append(await _team_roster_admin_text(team))
        buttons.append([InlineKeyboardButton(text=f"✅ {team['name'][:24]}", callback_data=f"tadmin:approve:{team['id']}"),
                        InlineKeyboardButton(text="❌", callback_data=f"tadmin:reject:{team['id']}")])
    if not rows:
        out.append("Новых заявок нет.")
    buttons.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=f"tadmin:open:{tid}")])
    await admin.edit(call.bot, call.message.chat.id, call.message.message_id, "\n".join(out), InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data.regexp(r"^tadmin:generate:\d+$"))
async def generate_bracket_handler(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    tid = int(call.data.split(":")[2])
    try:
        await generate_bracket(tid, call.bot)
    except ValueError as exc:
        await call.answer(str(exc), show_alert=True)
        return
    # Создание сетки одновременно запускает турнир. Раньше статус оставался
    # ready и требовал ещё одного неочевидного нажатия «Запустить».
    await notify_tournament_start(call.bot, tid)
    await _send_bracket_photo(call.bot, call.message.chat.id, tid, admin_view=True)
    await call.answer("Сетка создана — турнир запущен, фиолетовая сетка отправлена игрокам.")
    await admin_open_tournament_refresh(call, tid)


@router.callback_query(F.data.regexp(r"^tadmin:start:\d+$"))
async def start_tournament_handler(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    tid = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT title,status,launch_notified_at FROM tournaments WHERE id=?", (tid,))
        tr = await cur.fetchone()
        if not tr:
            await db.rollback()
            await call.answer("Турнир не найден", show_alert=True)
            return
        if tr["status"] == "ready":
            cur = await db.execute("SELECT COUNT(*) FROM tournament_matches WHERE tournament_id=?", (tid,))
            matches_count = int((await cur.fetchone())[0])
            cur = await db.execute("SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=? AND status='approved'", (tid,))
            teams_count = int((await cur.fetchone())[0])
            if matches_count <= 0 or teams_count < 2:
                await db.rollback()
                await call.answer("Сетка пуста или одобрено меньше двух команд", show_alert=True)
                return
            await db.execute("UPDATE tournaments SET status='ongoing',started_at=? WHERE id=? AND status='ready'", (int(time.time()), tid))
        elif tr["status"] == "ongoing" and int(tr["launch_notified_at"] or 0) == 0:
            # Backward compatibility: старые турниры уже могли иметь сетку и статус ongoing,
            # но не получили стартовые уведомления из-за прежнего интерфейса.
            pass
        else:
            await db.rollback()
            await call.answer("Турнир уже запущен или закрыт", show_alert=True)
            return
        await db.commit()
    await _close_pending_tournament_applications(call.bot, tid)
    await notify_tournament_start(call.bot, tid)
    await call.answer("Турнир запущен! Игрокам отправлены пары.")
    await admin_open_tournament_refresh(call, tid)


async def notify_tournament_start(bot, tid: int) -> None:
    """Send the freshly generated violet bracket image and each team's first pairing."""
    tr = await _get_tournament(tid)
    if not tr:
        return
    teams = await _teams(tid, "approved")
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT round_no,match_no,team_a_id,team_b_id FROM tournament_matches "
            "WHERE tournament_id=? AND round_no=1 AND match_kind='main' ORDER BY match_no", (tid,)
        )
        matches = await cur.fetchall()
    pair_by_team: dict[int, str] = {}
    for round_no, match_no, team_a_id, team_b_id in matches:
        if team_a_id and team_b_id:
            a_name = await _team_name(int(team_a_id))
            b_name = await _team_name(int(team_b_id))
            pair = f"Твой первый матч: <b>{html.escape(a_name)}</b> vs <b>{html.escape(b_name)}</b>."
            pair_by_team[int(team_a_id)] = pair
            pair_by_team[int(team_b_id)] = pair
        elif team_a_id or team_b_id:
            survivor = int(team_a_id or team_b_id)
            pair_by_team[survivor] = "В первом раунде у твоей команды свободный проход (bye). Жди следующего соперника."
    try:
        bracket_path = await _render_bracket_png(tid)
    except Exception:
        logging.exception("Не удалось сформировать картинку сетки турнира #%s", tid)
        bracket_path = None

    sent_to: set[int] = set()
    for team in teams:
        team_id = int(team["id"])
        detail = pair_by_team.get(team_id, "Открой сетку турнира в Aki faceit, чтобы посмотреть следующий матч.")
        caption = (
            f"🏆 <b>Турнир начался: {html.escape(tr['title'])}</b>\n"
            f"Режим: {_mode_name(int(tr['mode_size']))} · формат {str(tr.get('series_format') or 'bo1').upper()} (финал BO5)\n"
            f"{detail}\nAki faceit | StandRazval"
        )
        try:
            recipients = [int(x) for x in json.loads(team["members_json"])]
        except (ValueError, TypeError, json.JSONDecodeError):
            recipients = []
        for uid in recipients:
            if uid in sent_to:
                continue
            sent_to.add(uid)
            try:
                prefs = await features.get_notification_prefs(uid) if hasattr(features, "get_notification_prefs") else {"tournaments": 1}
                if not prefs.get("tournaments", 1):
                    continue
                if bracket_path:
                    await bot.send_photo(uid, FSInputFile(bracket_path), caption=caption[:1024])
                else:
                    await features.notify(bot, uid, "tournaments", caption)
            except Exception:
                logging.exception("Не удалось отправить сетку игроку %s турнира #%s", uid, tid)
                with contextlib.suppress(Exception):
                    await features.notify(bot, uid, "tournaments", caption)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE tournaments SET launch_notified_at=? WHERE id=? AND status='ongoing' AND launch_notified_at=0",
            (int(time.time()), tid),
        )
        await db.commit()


async def _team_playing_roster(team: dict, mode_size: int) -> list[int]:
    """В турнире играют только основные; запасные остаются в составе, но не входят в матч."""
    try:
        members = [int(x) for x in json.loads(team.get("members_json") or "[]")]
    except (TypeError, ValueError, json.JSONDecodeError):
        members = []
    if int(mode_size) == 1:
        return members[:1]
    try:
        starters = [int(x) for x in json.loads(team.get("starters_json") or "[]")]
    except (TypeError, ValueError, json.JSONDecodeError):
        starters = []
    if not starters:
        starters = members[:int(mode_size)]
    return starters[:int(mode_size)]


async def _match_participants(mid: int):
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT tm.*,t.title,t.mode_size,t.series_format,t.status AS tournament_status "
            "FROM tournament_matches tm JOIN tournaments t ON t.id=tm.tournament_id WHERE tm.id=?", (mid,)
        )
        match = await cur.fetchone()
        if not match:
            return None
        cur = await db.execute("SELECT * FROM tournament_teams WHERE id IN (?,?)", (match["team_a_id"], match["team_b_id"]))
        teams = {int(r["id"]): dict(r) for r in await cur.fetchall()}
    if match["team_a_id"] not in teams or match["team_b_id"] not in teams:
        return None
    a, b = teams[int(match["team_a_id"])], teams[int(match["team_b_id"])]
    mode = int(match["mode_size"])
    ids_a = await _team_playing_roster(a, mode)
    ids_b = await _team_playing_roster(b, mode)
    cap_a = int(a.get("captain_user_id") or (ids_a[0] if ids_a else 0))
    cap_b = int(b.get("captain_user_id") or (ids_b[0] if ids_b else 0))
    if mode == 1:
        ids_a = ids_a[:1]
        ids_b = ids_b[:1]
        expected_a, expected_b = ids_a, ids_b
    else:
        expected_a, expected_b = [cap_a], [cap_b]
    if not ids_a or not ids_b or set(ids_a) & set(ids_b):
        return None
    return dict(match), a, b, ids_a, ids_b, cap_a, cap_b, expected_a, expected_b


async def _final_is_waiting_for_third_place(db, tournament_id: int, match_row) -> bool:
    """Only the main final is gated by bronze; the bronze match itself must be startable."""
    if str(match_row["match_kind"] or "main") != "main":
        return False
    cur = await db.execute(
        "SELECT MAX(round_no) FROM tournament_matches WHERE tournament_id=? AND match_kind='main'", (tournament_id,)
    )
    last_round = int((await cur.fetchone())[0] or 1)
    if int(match_row["round_no"]) != last_round:
        return False
    cur = await db.execute(
        "SELECT status FROM tournament_matches WHERE tournament_id=? AND match_kind='third_place' LIMIT 1",
        (tournament_id,),
    )
    bronze = await cur.fetchone()
    return bool(bronze and str(bronze[0]) not in ("completed", "bye", "void"))


async def _tournament_participants_busy(
    user_ids: list[int], allowed_match_ids: set[int] | None = None
) -> list[tuple[int, str]]:
    """Return players busy elsewhere, ignoring only locks from this BO series' approved maps."""
    import bot as game_bot
    allowed_match_ids = {int(x) for x in (allowed_match_ids or set())}
    busy: list[tuple[int, str]] = []
    for raw_uid in sorted(set(int(x) for x in user_ids)):
        uid = int(raw_uid)
        lock = game_bot.match_locks.get(uid)
        if lock is not None and int(getattr(lock, "match_id", 0) or 0) not in allowed_match_ids:
            busy.append((uid, "уже находится в матче"))
            continue
        try:
            queued_mode = game_bot.find_queue(uid)
        except Exception:
            queued_mode = None
        if queued_mode is not None:
            busy.append((uid, "уже находится в поиске матча"))
    return busy


async def start_match_confirmation(bot, mid: int) -> tuple[bool, str]:
    """Администратор запускает 300-секундное подтверждение матча."""
    info = await _match_participants(mid)
    if not info:
        return False, "Не удалось определить основной состав матча. Проверь заявку клана."
    match, team_a, team_b, ids_a, ids_b, cap_a, cap_b, expected_a, expected_b = info
    if match["tournament_status"] != "ongoing" or match["status"] != "waiting":
        return False, "Этот матч уже запущен или обработан."
    busy = await _tournament_participants_busy(ids_a + ids_b)
    if busy:
        uid, reason = busy[0]
        return False, f"Игрок {uid} {reason}. Сначала он должен освободиться от другого матча/поиска."
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM tournament_matches WHERE id=?", (mid,))
        row = await cur.fetchone()
        if not row or row["status"] != "waiting":
            await db.rollback()
            return False, "Матч уже изменился. Обнови сетку."
        if await _final_is_waiting_for_third_place(db, int(row["tournament_id"]), row):
            await db.rollback()
            return False, "Сначала нужно провести матч за 3 место, затем откроется финал."
        deadline = int(time.time()) + READY_SECONDS
        await db.execute(
            "UPDATE tournament_matches SET status='confirming',ready_deadline=?,ready_json='{}' WHERE id=? AND status='waiting'",
            (deadline, mid),
        )
        await db.commit()
    text = (
        f"🏆 <b>Турнирный матч: {html.escape(match['title'])}</b>\n"
        f"{html.escape(team_a['name'])} vs {html.escape(team_b['name'])}\n"
        f"Подтверди участие в течение <b>300 секунд</b>. Если подтвердит только одна сторона, она пройдёт дальше автоматически.\n"
        f"Если никто не подтвердит, матч будет перенесён."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="✅ Подтвердить матч", callback_data=f"tmatch:ready:{mid}")]])
    for uid in sorted(set(expected_a + expected_b)):
        try:
            await bot.send_message(uid, text, reply_markup=kb)
        except Exception:
            logging.exception("Не удалось отправить подтверждение турнира #%s игроку %s", mid, uid)
    old = _ready_tasks.pop(mid, None)
    if old and old is not asyncio.current_task():
        old.cancel()
    _ready_tasks[mid] = asyncio.create_task(_ready_timeout(bot, mid, READY_SECONDS))
    return True, "Подтверждение отправлено. Ожидание — 300 секунд."


@router.callback_query(F.data.regexp(r"^tadmin:matchstart:\d+$"))
async def admin_start_tournament_match(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    mid = int(call.data.split(":")[2])
    ok, message = await start_match_confirmation(call.bot, mid)
    await call.answer(message, show_alert=not ok)
    if ok:
        tid = (await _match_participants(mid))[0]["tournament_id"]
        await _send_bracket_photo(call.bot, call.message.chat.id, int(tid), admin_view=True)


@router.callback_query(F.data.regexp(r"^tmatch:ready:\d+$"))
async def tournament_player_ready(call: CallbackQuery):
    mid = int(call.data.split(":")[2])
    info = await _match_participants(mid)
    if not info:
        await call.answer("Матч не найден.", show_alert=True)
        return
    match, team_a, team_b, ids_a, ids_b, cap_a, cap_b, expected_a, expected_b = info
    uid = int(call.from_user.id)
    side = "a" if uid in expected_a else ("b" if uid in expected_b else None)
    if side is None:
        await call.answer("Подтверждать матч могут только участники 1v1 или капитаны команд.", show_alert=True)
        return
    should_start = False
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT status,ready_deadline,ready_json FROM tournament_matches WHERE id=?", (mid,))
        row = await cur.fetchone()
        if not row or row[0] != "confirming" or int(row[1] or 0) < int(time.time()):
            await db.rollback()
            await call.answer("Время подтверждения истекло или матч уже изменён.", show_alert=True)
            return
        try:
            ready = json.loads(row[2] or "{}")
        except json.JSONDecodeError:
            ready = {}
        values = set(int(x) for x in ready.get(side, []))
        if uid in values:
            await db.rollback()
            await call.answer("Ты уже подтвердил матч.")
            return
        values.add(uid)
        ready[side] = sorted(values)
        await db.execute("UPDATE tournament_matches SET ready_json=? WHERE id=? AND status='confirming'",
                         (json.dumps(ready), mid))
        if set(expected_a).issubset(set(int(x) for x in ready.get("a", []))) and set(expected_b).issubset(set(int(x) for x in ready.get("b", []))):
            cur = await db.execute(
                "UPDATE tournament_matches SET status='playing',ready_deadline=0 WHERE id=? AND status='confirming'", (mid,)
            )
            should_start = cur.rowcount == 1
        await db.commit()
    with contextlib.suppress(Exception):
        await call.message.edit_reply_markup(reply_markup=None)
    if should_start:
        task = _ready_tasks.pop(mid, None)
        if task and task is not asyncio.current_task():
            task.cancel()
        ok, err = await _start_tournament_game(call.bot, mid)
        if not ok:
            await call.bot.send_message(call.message.chat.id, f"⚠️ Не удалось запустить турнирный матч: {html.escape(err)}")
        else:
            await call.answer("Обе стороны готовы — матч запускается!")
            for aid in admin.admin_ids():
                with contextlib.suppress(Exception):
                    await _send_bracket_photo(call.bot, int(aid), int(match["tournament_id"]), admin_view=True)
    else:
        await call.answer("✅ Готовность подтверждена. Ждём вторую сторону.")


async def _ready_timeout(bot, mid: int, delay: int) -> None:
    """Истекает ready-check: одна подтвердившая сторона проходит дальше, обе — перенос."""
    try:
        await asyncio.sleep(max(0, delay))
        info = await _match_participants(mid)
        if not info:
            return
        match, team_a, team_b, ids_a, ids_b, cap_a, cap_b, expected_a, expected_b = info
        start_game = False
        auto_winner = None
        auto_loser = None
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "SELECT status,ready_deadline,ready_json,best_of,team_a_id,team_b_id,round_no,match_no,tournament_id "
                "FROM tournament_matches WHERE id=?", (mid,)
            )
            row = await cur.fetchone()
            if not row or row[0] != "confirming" or int(row[1] or 0) > int(time.time()):
                await db.rollback()
                return
            try:
                ready = json.loads(row[2] or "{}")
            except (TypeError, json.JSONDecodeError):
                ready = {}
            ready_a = set(int(x) for x in ready.get("a", []))
            ready_b = set(int(x) for x in ready.get("b", []))
            a_ok = set(expected_a).issubset(ready_a)
            b_ok = set(expected_b).issubset(ready_b)
            if a_ok and b_ok:
                cur = await db.execute(
                    "UPDATE tournament_matches SET status='playing',ready_deadline=0 "
                    "WHERE id=? AND status='confirming'", (mid,)
                )
                start_game = cur.rowcount == 1
                await db.commit()
            elif not a_ok and not b_ok:
                await db.execute(
                    "UPDATE tournament_matches SET status='waiting',ready_deadline=0,ready_json='{}' "
                    "WHERE id=? AND status='confirming'", (mid,)
                )
                await db.commit()
                await _notify_tournament_teams(
                    bot, int(match["tournament_id"]),
                    f"⏸ Матч турнира <b>{html.escape(match['title'])}</b> перенесён: ни одна сторона не подтвердила участие за 300 секунд."
                )
                for aid in admin.admin_ids():
                    with contextlib.suppress(Exception):
                        await bot.send_message(aid, f"⏸ Турнир #{match['tournament_id']}: обе стороны не подтвердили матч #{mid}. Он возвращён в ожидание.")
                    with contextlib.suppress(Exception):
                        await _send_bracket_photo(bot, aid, int(match["tournament_id"]), admin_view=True)
                return
            else:
                auto_winner = int(row[4] if a_ok else row[5])
                auto_loser = int(row[5] if a_ok else row[4])
                target = int(row[3] or 1) // 2 + 1
                cur = await db.execute(
                    "UPDATE tournament_matches SET status='completed',winner_team_id=?,wins_a=?,wins_b=?,score_a=?,score_b=?,ready_deadline=0 "
                    "WHERE id=? AND status='confirming'",
                    (auto_winner, target if a_ok else 0, target if b_ok else 0,
                     target if a_ok else 0, target if b_ok else 0, mid),
                )
                if cur.rowcount != 1:
                    await db.rollback()
                    return
                tid, rnd, no = int(row[8]), int(row[6]), int(row[7])
                await db.commit()
                await _advance_winner(tid, rnd, no, auto_winner, bot=bot)
                winner_name = await _team_name(auto_winner)
                loser_name = await _team_name(auto_loser)
                await _notify_tournament_teams(
                    bot, tid,
                    f"⛔ Матч турнира завершён без игры: <b>{html.escape(winner_name)}</b> проходит дальше, "
                    f"потому что <b>{html.escape(loser_name)}</b> не подтвердила участие за 300 секунд."
                )
                for aid in admin.admin_ids():
                    with contextlib.suppress(Exception):
                        await _send_bracket_photo(bot, aid, tid, admin_view=True)
                return
        if start_game:
            ok, err = await _start_tournament_game(bot, mid)
            for aid in admin.admin_ids():
                with contextlib.suppress(Exception):
                    if ok:
                        await _send_bracket_photo(bot, int(aid), int(match["tournament_id"]), admin_view=True)
                    else:
                        await bot.send_message(aid, f"⚠️ Не удалось запустить турнирный матч #{mid}: {html.escape(err)}")
                        await _send_bracket_photo(bot, int(aid), int(match["tournament_id"]), admin_view=True)
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.exception("Ошибка таймера подтверждения турнирного матча #%s", mid)
    finally:
        current = asyncio.current_task()
        if _ready_tasks.get(mid) is current:
            _ready_tasks.pop(mid, None)


async def restore_tournament_match_tasks(bot) -> None:
    """Восстанавливает ожидания подтверждений после перезапуска и страхует сиротские матчи."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id,ready_deadline FROM tournament_matches WHERE status='confirming'")
        confirms = await cur.fetchall()
        cur = await db.execute("SELECT id,game_match_id,game_no FROM tournament_matches WHERE status='playing'")
        playing = await cur.fetchall()
    for mid, deadline in confirms:
        remain = max(0, int(deadline or 0) - int(time.time()))
        task = _ready_tasks.get(int(mid))
        if task and not task.done():
            task.cancel()
        _ready_tasks[int(mid)] = asyncio.create_task(_ready_timeout(bot, int(mid), remain))
    # A Veto is persisted before tournament_matches.game_match_id is written.
    # If the process crashes in that tiny window, recover the relationship by
    # tournament_match_id/game_no instead of treating a valid active game as lost.
    import mapveto
    active_vetos = {}
    for veto in list(mapveto.vetos.values()):
        tmid = int(getattr(veto, "tournament_match_id", 0) or 0)
        tgame = int(getattr(veto, "tournament_game_no", 0) or 0)
        if tmid and tgame:
            active_vetos[(tmid, tgame)] = veto

    for mid_raw, game_id_raw, game_no_raw in playing:
        mid = int(mid_raw)
        game_no = int(game_no_raw or 1)
        game_id = int(game_id_raw or 0)
        veto = active_vetos.get((mid, game_no))
        if veto is not None and (not game_id or game_id == int(veto.match_id)):
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("BEGIN IMMEDIATE")
                await db.execute(
                    "UPDATE tournament_matches SET game_match_id=?,host_id=?,side1=? WHERE id=? AND status='playing'",
                    (int(veto.match_id), int(veto.host or 0), str((veto.sides or ("CT",))[0]), mid),
                )
                await db.execute(
                    "INSERT INTO tournament_match_games(tournament_match_id,game_no,game_match_id,map_key,side1,host_id,status,created_at) "
                    "VALUES(?,?,?,?,?,?,'playing',?) ON CONFLICT(tournament_match_id,game_no) DO UPDATE SET "
                    "game_match_id=excluded.game_match_id,map_key=excluded.map_key,side1=excluded.side1,host_id=excluded.host_id "
                    "WHERE tournament_match_games.status IN ('playing','aborted')",
                    (mid, game_no, int(veto.match_id), str(veto.map or ""), str((veto.sides or ("CT",))[0]),
                     int(veto.host or 0), int(time.time())),
                )
                await db.commit()
            continue
        active_by_id = mapveto.vetos.get(game_id) if game_id else None
        if (active_by_id is not None
                and int(getattr(active_by_id, "tournament_match_id", 0) or 0) == mid
                and int(getattr(active_by_id, "tournament_game_no", 0) or 0) == game_no):
            continue
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                "UPDATE tournament_match_games SET status='aborted' WHERE tournament_match_id=? AND game_no=? AND status IN ('playing','review')",
                (mid, game_no),
            )
            await db.execute(
                "UPDATE tournament_matches SET status='waiting_next',game_match_id=NULL,game_no=?,ready_deadline=0 "
                "WHERE id=? AND status='playing' AND (game_match_id IS NULL OR game_match_id=?)",
                (max(0, game_no - 1), mid, game_id),
            )
            await db.commit()
        for aid in admin.admin_ids():
            with contextlib.suppress(Exception):
                await bot.send_message(aid, f"⚠️ Турнирный матч #{mid}: активная карта не восстановилась. Запусти её повторно из сетки; подтверждение участников повторять не нужно.")


async def _rollback_unstarted_tournament_game(mid: int) -> None:
    """Return a failed map launch to a retryable state without skipping game_no."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT game_no,status,game_match_id FROM tournament_matches WHERE id=?", (mid,))
        row = await cur.fetchone()
        if row and row[1] == "playing" and row[2] is None:
            # A failed first map must return to the ready-check button. Later BO
            # maps return to waiting_next and keep the already-confirmed series.
            current_game_no = int(row[0] or 1)
            cur = await db.execute("SELECT wins_a,wins_b FROM tournament_matches WHERE id=?", (mid,))
            wins = await cur.fetchone()
            first_map = current_game_no <= 1 and (not wins or (int(wins[0] or 0) == 0 and int(wins[1] or 0) == 0))
            if first_map:
                await db.execute(
                    "UPDATE tournament_matches SET status='waiting',game_no=1,game_match_id=NULL,ready_deadline=0,ready_json='{}' "
                    "WHERE id=? AND status='playing' AND game_match_id IS NULL",
                    (mid,),
                )
            else:
                await db.execute(
                    "UPDATE tournament_matches SET status='waiting_next',game_no=?,game_match_id=NULL,ready_deadline=0 "
                    "WHERE id=? AND status='playing' AND game_match_id IS NULL",
                    (max(1, current_game_no - 1), mid),
                )
        await db.commit()


async def _start_tournament_game(bot, mid: int) -> tuple[bool, str]:
    """Запускает карту под блокировкой, общей с отменой турнира."""
    async with _match_launch_lock(mid):
        return await _start_tournament_game_locked(bot, mid)


async def _start_tournament_game_locked(bot, mid: int) -> tuple[bool, str]:
    """Запускает одну карту серии: для 1v1 Training Outside, для команд — обычный Map Veto."""
    info = await _match_participants(mid)
    if not info:
        await _rollback_unstarted_tournament_game(mid)
        return False, "состав команд не найден"
    match, team_a, team_b, ids_a, ids_b, cap_a, cap_b, expected_a, expected_b = info
    if str(match.get("tournament_status")) != "ongoing" or str(match.get("status")) != "playing":
        return False, "турнир или матч уже отменён либо изменён"
    mode = int(match["mode_size"])
    import bot as game_bot
    import mapveto
    # Во время BO-серии игроки остаются заблокированы до конца серии. При
    # следующей карте разрешаем только lock от уже подтверждённой карты ЭТОГО
    # турнирного матча; lock от обычного матча или другой серии остаётся конфликтом.
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT game_match_id FROM tournament_match_games "
            "WHERE tournament_match_id=? AND status='approved' AND game_match_id IS NOT NULL",
            (mid,),
        )
        allowed_series_locks = {int(r[0]) for r in await cur.fetchall() if r[0] is not None}
    busy = await _tournament_participants_busy(ids_a + ids_b, allowed_match_ids=allowed_series_locks)
    if busy:
        await _rollback_unstarted_tournament_game(mid)
        uid, reason = busy[0]
        return False, f"Игрок {uid} {reason}; пара возвращена в ожидание."
    for uid in ids_a + ids_b:
        try:
            status = await admin.get_status(int(uid))
        except Exception:
            logging.exception("Не удалось проверить ограничения игрока %s перед турниром", uid)
            await _rollback_unstarted_tournament_game(mid)
            return False, f"не удалось проверить ограничения игрока {uid}"
        if status.get("banned") or status.get("muted"):
            await _rollback_unstarted_tournament_game(mid)
            return False, f"игрок {uid} заблокирован или замучен и не может начать турнирный матч"
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        placeholders = ",".join("?" for _ in (ids_a + ids_b))
        cur = await db.execute(
            f"SELECT user_id,nickname,elo,matches_played FROM players WHERE user_id IN ({placeholders})",
            tuple(ids_a + ids_b),
        )
        player_rows = {int(r["user_id"]): dict(r) for r in await cur.fetchall()}
    if set(player_rows) != set(ids_a + ids_b):
        await _rollback_unstarted_tournament_game(mid)
        return False, "кто-то из основного состава больше не зарегистрирован"
    players_a, players_b = [], []
    try:
        for team_ids, bucket in ((ids_a, players_a), (ids_b, players_b)):
            for uid in team_ids:
                r = player_rows[uid]
                lang = await i18n.get_lang(uid)
                placeholder = await bot.send_message(uid, f"🏆 Турнирный матч · {html.escape(match['title'])}\nПодготовка игровой комнаты…")
                bucket.append(game_bot.Searcher(
                    user_id=uid, nickname=str(r["nickname"]), elo=int(r["elo"]),
                    played=int(r["matches_played"] or 0), chat_id=uid,
                    message_id=placeholder.message_id, started=time.time(), lang=lang, has_photo=False,
                ))
        game_id = await mapveto.allocate_match_id(f"{mode}v{mode}", players_a, players_b)
        game_no = int(match["game_no"] or 1)
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute("SELECT best_of,maps_json FROM tournament_matches WHERE id=?", (mid,))
            series_row = await cur.fetchone()
        best_of = int(series_row["best_of"] or 1) if series_row else 1
        try:
            saved_maps = json.loads(series_row["maps_json"] or "[]") if series_row else []
        except (TypeError, ValueError):
            saved_maps = []
        preselected_map = saved_maps[game_no - 1] if game_no > 1 and len(saved_maps) >= game_no else None
        veto = await mapveto.start(
            bot, game_id, f"{mode}v{mode}", players_a, players_b,
            tournament_match_id=int(mid), tournament_game_no=game_no,
            fixed_captains=(cap_a, cap_b) if mode > 1 else None,
            host_after_veto=bool(mode > 1 and preselected_map is None),
            series_best_of=best_of if mode > 1 and game_no == 1 else 1,
            preselected_map=preselected_map,
        )
        # В турнире блокировка действует до подтверждения результата администратором.
        for p in veto.players:
            game_bot.match_locks[p.user_id] = game_bot.MatchLock(
                veto.match_id, p.chat_id, p.message_id, p.lang, p.has_photo
            )
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            await db.execute(
                "INSERT INTO tournament_match_games(tournament_match_id,game_no,game_match_id,map_key,side1,host_id,status,created_at) "
                "VALUES(?,?,?,?,?,?,'playing',?) ON CONFLICT(tournament_match_id,game_no) DO UPDATE SET "
                "game_match_id=excluded.game_match_id,map_key=excluded.map_key,side1=excluded.side1,host_id=excluded.host_id,photo_id=NULL,status='playing',created_at=excluded.created_at",
                (mid, int(match["game_no"] or 1), game_id, str(veto.map or ""), str(veto.sides[0]), veto.host, int(time.time())),
            )
            cur = await db.execute(
                "UPDATE tournament_matches SET status='playing',game_match_id=?,host_id=?,side1=?,ready_deadline=0 "
                "WHERE id=? AND status IN ('playing','waiting_next') AND (game_match_id IS NULL OR game_match_id=?)",
                (game_id, veto.host, str(veto.sides[0]), mid, game_id),
            )
            if cur.rowcount != 1:
                await db.rollback()
                raise RuntimeError("Турнирный матч уже изменился — игровая карта не привязана")
            await db.commit()
        # mapveto.start() has already persisted the Veto. A later persistence error
        # should not destroy a game whose tournament row is committed and active.
        try:
            await mapveto.persist(veto)
        except Exception:
            logging.exception("Не удалось обновить сохранение интерфейса Veto #%s; матч остаётся активным", game_id)
        return True, ""
    except Exception as exc:
        logging.exception("Не удалось запустить карту турнира #%s", mid)
        if 'game_id' in locals():
            with contextlib.suppress(Exception):
                await mapveto.discard(game_id)
            if 'game_bot' in locals():
                for player in (locals().get('players_a', []) + locals().get('players_b', [])):
                    lock = game_bot.match_locks.get(int(player.user_id))
                    if lock and int(getattr(lock, "match_id", 0)) == int(game_id):
                        game_bot.match_locks.pop(int(player.user_id), None)
        await _rollback_unstarted_tournament_game(mid)
        return False, str(exc)[:180]


async def start_next_game(bot, mid: int) -> tuple[bool, str]:
    """Следующая карта уже подтверждённой BO-серии; повторный ready-check не требуется."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT status,game_no,game_match_id FROM tournament_matches WHERE id=?", (mid,))
        row = await cur.fetchone()
        if not row or row[0] != "waiting_next":
            await db.rollback()
            return False, "Следующая карта сейчас недоступна."
        if row[2]:
            await db.rollback()
            return False, "Предыдущая карта ещё не закрыта."
        await db.execute("UPDATE tournament_matches SET status='playing',game_no=game_no+1 WHERE id=? AND status='waiting_next'", (mid,))
        await db.commit()
    ok, err = await _start_tournament_game(bot, mid)
    return ok, err


@router.callback_query(F.data.regexp(r"^tadmin:nextgame:\d+$"))
async def admin_next_tournament_game(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    mid = int(call.data.split(":")[2])
    ok, err = await start_next_game(call.bot, mid)
    await call.answer("Следующая карта запущена." if ok else err, show_alert=not ok)
    if ok:
        info = await _match_participants(mid)
        if info:
            await _send_bracket_photo(call.bot, call.message.chat.id, int(info[0]["tournament_id"]), admin_view=True)


async def accept_tournament_host_photo(message: Message, veto, photo_id: str) -> bool:
    """Сохраняет скриншот карты турнира и отправляет его судьям/участникам."""
    mid = int(getattr(veto, "tournament_match_id", 0) or 0)
    game_no = int(getattr(veto, "tournament_game_no", 0) or 0)
    if not mid or not game_no:
        return False
    info = await _match_participants(mid)
    if not info:
        return False
    match, team_a, team_b, ids_a, ids_b, *_ = info
    if message.from_user.id != int(veto.host or 0):
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT status,game_match_id FROM tournament_matches WHERE id=?", (mid,)
        )
        match_row = await cur.fetchone()
        cur = await db.execute(
            "SELECT status FROM tournament_match_games WHERE tournament_match_id=? AND game_no=? AND game_match_id=?",
            (mid, game_no, veto.match_id),
        )
        game_row = await cur.fetchone()
        if not match_row or match_row[0] != "playing" or int(match_row[1] or 0) != int(veto.match_id) or not game_row or game_row[0] != "playing":
            await db.rollback()
            await message.answer("Скриншот этой карты уже принят или матч изменился.")
            return True
        await db.execute(
            "UPDATE tournament_match_games SET photo_id=?,host_id=?,map_key=?,side1=?,status='review' "
            "WHERE tournament_match_id=? AND game_no=? AND game_match_id=? AND status='playing'",
            (photo_id, veto.host, str(veto.map or ""), str(veto.sides[0]), mid, game_no, veto.match_id),
        )
        await db.execute("UPDATE tournament_matches SET status='review',host_id=? WHERE id=? AND status='playing'", (veto.host, mid))
        await db.commit()
    title = html.escape(str(match["title"]))
    a_name, b_name = html.escape(team_a["name"]), html.escape(team_b["name"])
    caption = f"📸 <b>Скриншот турнира · {title}</b>\nКарта {game_no} · {html.escape(str(veto.map or 'Training Outside'))}\n{a_name} vs {b_name}\nОжидает проверки администратора."
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔍 Проверить результат", callback_data=f"tadmin:review:{mid}")]])
    for aid in admin.admin_ids():
        try:
            if message.photo:
                await message.bot.send_photo(aid, photo_id, caption=caption, reply_markup=kb)
            else:
                await message.bot.send_document(aid, photo_id, caption=caption, reply_markup=kb)
        except Exception:
            logging.exception("Не удалось отправить турнирный скриншот администратору %s", aid)
    recipients = sorted(set(ids_a + ids_b) - {int(veto.host)})
    for uid in recipients:
        try:
            caption_to_player = f"📸 Хост отправил скриншот турнира <b>{title}</b>. Результат ждёт проверки администратором."
            if message.photo:
                await message.bot.send_photo(uid, photo_id, caption=caption_to_player)
            else:
                await message.bot.send_document(uid, photo_id, caption=caption_to_player)
        except Exception:
            logging.exception("Не удалось показать турнирный скриншот участнику %s", uid)
    await message.answer("✅ Скриншот турнира отправлен администраторам. Ожидай проверки результата.")
    return True


@router.callback_query(F.data.regexp(r"^tadmin:review:\d+$"))
async def admin_review_tournament_photo(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    mid = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT tm.tournament_id,tm.game_no,tm.team_a_id,tm.team_b_id,t.mode_size,t.title,g.photo_id,g.map_key,g.side1,g.status "
            "FROM tournament_matches tm JOIN tournaments t ON t.id=tm.tournament_id "
            "JOIN tournament_match_games g ON g.tournament_match_id=tm.id AND g.game_no=tm.game_no WHERE tm.id=?", (mid,)
        )
        row = await cur.fetchone()
    if not row or row[9] != "review" or not row[6]:
        await call.answer("Скриншот не найден или уже проверен.", show_alert=True)
        return
    a_name, b_name = await _team_name(row[2]), await _team_name(row[3])
    prompt = (f"🏆 <b>{html.escape(row[5])}</b> · {_mode_name(int(row[4]))}\n"
              f"Карта {row[1]} · {html.escape(str(row[7] or 'Training Outside'))}\n"
              f"{html.escape(a_name)} vs {html.escape(b_name)}\n"
              f"Начальная сторона команды A: {row[8]}\n\n"
              + ("Для 1v1 введи убийства A:B без ограничения по раундам." if int(row[4]) == 1 else
                 f"Введи итог CT:T с табло. Команда A начала за {str(row[8]).upper()}; после "
                 f"{7 if int(row[4]) == 2 else 9} сыгранных раундов стороны меняются, и бот сам определит, за какую сторону команда A закончила."))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Ввести счёт и подтвердить", callback_data=f"tadmin:score:{mid}")],
        [InlineKeyboardButton(text="🔄 Попросить переслать скрин", callback_data=f"tadmin:rejectphoto:{mid}")],
    ])
    try:
        await call.bot.send_photo(call.message.chat.id, row[6], caption=prompt, reply_markup=kb)
    except Exception:
        await call.bot.send_message(call.message.chat.id, prompt, reply_markup=kb)
    await call.answer()


@router.callback_query(F.data.regexp(r"^tadmin:score:\d+$"))
async def admin_tournament_score_start(call: CallbackQuery, state: FSMContext):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    mid = int(call.data.split(":")[2])
    info = await _match_participants(mid)
    if not info or info[0]["status"] != "review":
        await call.answer("Матч не ожидает проверки.", show_alert=True)
        return
    mode = int(info[0]["mode_size"])
    await state.clear()
    await state.set_state(TournamentFlow.match_score)
    await state.update_data(tournament_match_id=mid)
    if mode == 1:
        prompt = "Введи количество убийств в формате <code>A:B</code>. Например <code>57:49</code>. Ограничения на число раундов нет."
    else:
        game = None
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            cur = await db.execute(
                "SELECT side1 FROM tournament_match_games WHERE tournament_match_id=? AND game_no=? AND status='review'",
                (mid, int(info[0].get("game_no") or 1)),
            )
            game = await cur.fetchone()
        start_side = str(game[0] if game else "CT").upper()
        swap_after = 7 if mode == 2 else 9
        target = 8 if mode == 2 else 10
        final_side = "T" if start_side == "CT" else "CT"
        prompt = (
            f"Введи итоговый счёт со скриншота в формате <code>CT:T</code>.\n"
            f"Команда A начала за <b>{start_side}</b>. После {swap_after} сыгранных раундов стороны меняются, "
            f"поэтому при обычном завершении команда A заканчивает за <b>{final_side}</b>.\n"
            f"Победитель должен иметь ровно <b>{target}</b> раундов. Бот сам переведёт CT:T в счёт команд A:B."
        )
    await call.message.answer(prompt)
    await call.answer()


@router.message(TournamentFlow.match_score, F.text)
async def admin_tournament_score_save(message: Message, state: FSMContext):
    if not admin.is_admin(message.from_user.id):
        await state.clear()
        return
    match = re.fullmatch(r"\s*(\d{1,5})\s*[:\-]\s*(\d{1,5})\s*", message.text or "")
    if not match:
        await message.answer("Неверный формат. Введи два числа через двоеточие, например 8:6.")
        return
    first, second = map(int, match.groups())
    if first == second:
        await message.answer("Ничья невозможна. Проверь скриншот и введи счёт ещё раз.")
        return
    data = await state.get_data()
    mid = int(data["tournament_match_id"])
    info = await _match_participants(mid)
    if not info:
        await state.clear()
        await message.answer("Матч не найден.")
        return
    match_row, team_a, team_b, ids_a, ids_b, *_ = info
    mode = int(match_row["mode_size"])
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM tournament_match_games WHERE tournament_match_id=? AND game_no=? AND status='review'",
            (mid, int(match_row["game_no"] or 1)),
        )
        game = await cur.fetchone()
        if str(match_row.get("status")) != "review":
            game = None
    if not game:
        await state.clear()
        await message.answer("Скриншот уже обработан или отсутствует.")
        return
    if mode == 1:
        # Aimka: счёт — количество убийств игроков A:B, без лимита по раундам.
        score_a, score_b = first, second
        ct_score = t_score = None
    else:
        ct_score, t_score = first, second
        try:
            score_a, score_b, _swapped, _side_a_end = side_score_to_team_score(
                mode, str(game["side1"] or "CT"), ct_score, t_score
            )
        except ValueError as exc:
            await message.answer(f"❌ {html.escape(str(exc))} Проверь итог CT:T на скриншоте.")
            return
    winner_team_id = int(match_row["team_a_id"] if score_a > score_b else match_row["team_b_id"])
    # Транзакция делает подтверждение идемпотентным: один скриншот нельзя засчитать дважды.
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "UPDATE tournament_match_games SET ct_score=?,t_score=?,score_a=?,score_b=?,winner_team_id=?,status='approved',reviewed_at=?,reviewed_by=? "
            "WHERE id=? AND status='review' AND EXISTS (SELECT 1 FROM tournament_matches WHERE id=? AND status='review')",
            (ct_score, t_score, score_a, score_b, winner_team_id, int(time.time()), message.from_user.id, int(game["id"]), mid),
        )
        if cur.rowcount != 1:
            await db.rollback()
            await state.clear()
            await message.answer("Эта карта уже подтверждена другим администратором.")
            return
        wins_a = int(match_row["wins_a"] or 0) + (1 if winner_team_id == int(match_row["team_a_id"]) else 0)
        wins_b = int(match_row["wins_b"] or 0) + (1 if winner_team_id == int(match_row["team_b_id"]) else 0)
        needed = int(match_row["best_of"] or 1) // 2 + 1
        match_winner = int(match_row["team_a_id"] if wins_a >= needed else match_row["team_b_id"] if wins_b >= needed else 0)
        if match_winner:
            await db.execute(
                "UPDATE tournament_matches SET wins_a=?,wins_b=?,score_a=?,score_b=?,winner_team_id=?,status='completed',game_match_id=NULL "
                "WHERE id=? AND status='review'", (wins_a, wins_b, wins_a, wins_b, match_winner, mid),
            )
        else:
            await db.execute(
                "UPDATE tournament_matches SET wins_a=?,wins_b=?,score_a=?,score_b=?,status='waiting_next',game_match_id=NULL "
                "WHERE id=? AND status='review'", (wins_a, wins_b, wins_a, wins_b, mid),
            )
        await db.commit()
    await state.clear()
    # Для аимки статистика считается из результата дуэли автоматически. В командных
    # режимах K/D/A на скриншоте подтверждает администратор и заносит построчно.
    if mode == 1:
        duel_stats = []
        for uid, kills, deaths in ((int(ids_a[0]), score_a, score_b), (int(ids_b[0]), score_b, score_a)):
            async with aiosqlite.connect(DB_PATH) as db:
                cur = await db.execute("SELECT nickname FROM players WHERE user_id=?", (uid,))
                nick_row = await cur.fetchone()
            duel_stats.append((int(match_row["tournament_id"]), mid, int(match_row["game_no"] or 1), uid, str(nick_row[0] if nick_row else uid), int(kills), int(deaths), 0, int(time.time())))
        async with aiosqlite.connect(DB_PATH) as db:
            await db.executemany(
                "INSERT INTO tournament_player_stats(tournament_id,tournament_match_id,game_no,user_id,nickname,kills,deaths,assists,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(tournament_match_id,game_no,user_id) DO UPDATE SET "
                "nickname=excluded.nickname,kills=excluded.kills,deaths=excluded.deaths,assists=excluded.assists,created_at=excluded.created_at",
                duel_stats)
            await db.commit()
    else:
        async with aiosqlite.connect(DB_PATH) as db:
            db.row_factory = aiosqlite.Row
            marks = ",".join("?" for _ in (ids_a + ids_b))
            cur = await db.execute(f"SELECT user_id,nickname FROM players WHERE user_id IN ({marks}) ORDER BY nickname", tuple(ids_a + ids_b))
            stat_players = [dict(r) for r in await cur.fetchall()]
        await state.set_state(TournamentFlow.match_stats)
        await state.update_data(
            tournament_id=int(match_row["tournament_id"]), tournament_match_id=mid,
            game_no=int(match_row["game_no"] or 1), stat_player_ids=sorted(int(r["user_id"]) for r in stat_players),
            stat_player_names={str(int(r["user_id"])): str(r["nickname"]) for r in stat_players},
        )
        lines = ["📊 <b>Статистика карты для MVP турнира</b>",
                 "Введи всех игроков по одной строке в формате:",
                 "<code>TELEGRAM_ID KILLS DEATHS ASSISTS</code>", "",
                 *[f"• {html.escape(str(r['nickname']))} — <code>{int(r['user_id'])}</code>" for r in stat_players],
                 "", "После сохранения можно запускать следующую карту. Можно пропустить, но тогда статистика MVP будет неполной."]
        await message.answer("\n".join(lines), reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Пропустить статистику", callback_data="tstats:skip")]]))
    import mapveto
    import bot as game_bot
    game_id = int(game["game_match_id"] or 0)
    if game_id:
        await mapveto.discard(game_id)
    # На всём протяжении серии игроки остаются в матчевом lock; он снимается после победы в серии.
    if match_winner:
        for uid in ids_a + ids_b:
            lock = game_bot.match_locks.get(int(uid))
            if lock is not None and int(getattr(lock, "match_id", 0) or 0) == game_id:
                game_bot.match_locks.pop(int(uid), None)
            try:
                await message.bot.send_message(int(uid),
                    f"🏁 Турнирный матч <b>{html.escape(match_row['title'])}</b> завершён. "
                    f"Счёт серии: {wins_a}:{wins_b}. Победитель: <b>{html.escape(await _team_name(match_winner))}</b>.",
                    reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В меню", callback_data="profile:back")]]))
            except Exception:
                logging.exception("Не удалось уведомить участника турнира %s", uid)
        await _advance_winner(int(match_row["tournament_id"]), int(match_row["round_no"]), int(match_row["match_no"]), match_winner, bot=message.bot)
        await _notify_tournament_teams(message.bot, int(match_row["tournament_id"]),
            f"🏆 <b>{html.escape(await _team_name(match_winner))}</b> выиграла серию {wins_a}:{wins_b} и проходит дальше.")
        await message.answer("✅ Результат подтверждён. Победитель серии прошёл дальше.")
    else:
        await _notify_tournament_teams(message.bot, int(match_row["tournament_id"]),
            f"✅ Карта {match_row['game_no']} подтверждена: {score_a}:{score_b}. Счёт серии {wins_a}:{wins_b}. Нужна следующая карта.")
        await message.answer(f"✅ Карта подтверждена. Счёт серии {wins_a}:{wins_b}. В сетке доступен запуск следующей карты.")
    await _send_bracket_photo(message.bot, message.chat.id, int(match_row["tournament_id"]), admin_view=True)


@router.message(TournamentFlow.match_stats, F.text)
async def admin_tournament_stats_save(message: Message, state: FSMContext):
    if not admin.is_admin(message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    expected = {int(uid) for uid in data.get("stat_player_ids", [])}
    parsed: dict[int, tuple[int, int, int]] = {}
    for raw_line in (message.text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = re.fullmatch(r"(\d+)\s*[,; ]\s*(\d+)\s*[,; ]\s*(\d+)\s*[,; ]\s*(\d+)", line)
        if not match:
            await message.answer("Строка не распознана. Формат: <code>TELEGRAM_ID KILLS DEATHS ASSISTS</code>.")
            return
        uid, kills, deaths, assists = map(int, match.groups())
        if uid not in expected or uid in parsed:
            await message.answer("Есть лишний или повторяющийся ID. Введи каждого игрока текущего матча ровно один раз.")
            return
        parsed[uid] = (kills, deaths, assists)
    missing = expected - set(parsed)
    if missing:
        await message.answer("Не хватает статистики для ID: " + ", ".join(map(str, sorted(missing))))
        return
    names = data.get("stat_player_names", {})
    rows = [(int(data["tournament_id"]), int(data["tournament_match_id"]), int(data["game_no"]),
             uid, str(names.get(str(uid), uid)), *parsed[uid], int(time.time())) for uid in sorted(parsed)]
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executemany(
            "INSERT INTO tournament_player_stats(tournament_id,tournament_match_id,game_no,user_id,nickname,kills,deaths,assists,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(tournament_match_id,game_no,user_id) DO UPDATE SET "
            "nickname=excluded.nickname,kills=excluded.kills,deaths=excluded.deaths,assists=excluded.assists,created_at=excluded.created_at", rows)
        await db.commit()
    await state.clear()
    await message.answer("✅ Статистика карты сохранена и попадёт в расчёт MVP турнира.")
    try:
        await _refresh_completed_tournament_mvp(message.bot, int(data["tournament_id"]))
    except Exception:
        logging.exception("Не удалось обновить MVP после ввода статистики турнира #%s", data.get("tournament_id"))


@router.callback_query(F.data == "tstats:skip")
async def admin_tournament_stats_skip(call: CallbackQuery, state: FSMContext):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    if await state.get_state() == TournamentFlow.match_stats.state:
        await state.clear()
    await call.answer("Статистика этой карты пропущена", show_alert=True)


@router.callback_query(F.data.regexp(r"^tadmin:rejectphoto:\d+$"))
async def admin_reject_tournament_photo(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    mid = int(call.data.split(":")[2])
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT game_match_id,game_no FROM tournament_matches WHERE id=? AND status='review'", (mid,)
        )
        row = await cur.fetchone()
        if not row:
            await call.answer("Матч уже изменился.", show_alert=True)
            return
        await db.execute("UPDATE tournament_match_games SET status='playing',photo_id=NULL WHERE tournament_match_id=? AND game_no=? AND status='review'", (mid, row[1]))
        await db.execute("UPDATE tournament_matches SET status='playing' WHERE id=? AND status='review'", (mid,))
        await db.commit()
    import results
    if row[0]:
        results._sent.discard(int(row[0]))
    for uid in (await _match_participants(mid))[3] + (await _match_participants(mid))[4]:
        try:
            await call.bot.send_message(uid, "⚠️ Администратор попросил хоста переслать скриншот результата матча.")
        except Exception:
            pass
    await call.answer("Запрос на новый скриншот отправлен.")



async def _mark_empty_bracket_slots(db, tid: int, rounds: int) -> None:
    """Помечает как void узлы сетки, у которых оба предыдущих матча пустые.

    Без этого при 9–15 командах пустые ветки могли остаться waiting, из-за чего
    команда с bye доходила до полуфинала/финала и застревала без соперника.
    """
    for round_no in range(2, rounds + 1):
        matches_count = 1 << (rounds - round_no)
        for match_no in range(1, matches_count + 1):
            first_child = (match_no - 1) * 2 + 1
            second_child = first_child + 1
            cur = await db.execute(
                "SELECT status FROM tournament_matches WHERE tournament_id=? AND round_no=? AND match_no IN (?,?) ORDER BY match_no",
                (tid, round_no - 1, first_child, second_child),
            )
            child_statuses = [row[0] for row in await cur.fetchall()]
            if len(child_statuses) == 2 and child_statuses == ["void", "void"]:
                await db.execute(
                    "UPDATE tournament_matches SET status='void' WHERE tournament_id=? AND round_no=? AND match_no=? AND status='waiting' AND team_a_id IS NULL AND team_b_id IS NULL",
                    (tid, round_no, match_no),
                )


async def generate_bracket(tid: int, bot=None) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT * FROM tournaments WHERE id=?", (tid,))
        tr = await cur.fetchone()
        if not tr or tr["status"] != "open":
            await db.rollback()
            raise ValueError("Регистрация уже закрыта или турнир не найден")
        cur = await db.execute("SELECT * FROM tournament_teams WHERE tournament_id=? AND status='approved' ORDER BY seed,id", (tid,))
        teams = [dict(r) for r in await cur.fetchall()]
        if len(teams) < 2:
            await db.rollback()
            raise ValueError("Нужно минимум две одобренные команды")
        if len(teams) > tr["max_teams"]:
            await db.rollback()
            raise ValueError("Превышен лимит команд")
        cur = await db.execute("SELECT COUNT(*) FROM tournament_matches WHERE tournament_id=?", (tid,))
        if int((await cur.fetchone())[0]):
            await db.rollback()
            raise ValueError("Сетка уже создана")
        # Случайно распределяем посевы, затем фиксируем формат каждой серии.
        random.shuffle(teams)
        size = 1 << (len(teams) - 1).bit_length()
        rounds = int(math.log2(size))
        base_best_of = {"bo1": 1, "bo3": 3, "bo5": 5}.get(str(tr["series_format"]).lower(), 1)
        for r in range(1, rounds + 1):
            matches_count = size // (2 ** r)
            # Последний раунд всегда BO5, независимо от формата турнира.
            best_of = 5 if r == rounds else base_best_of
            for m in range(1, matches_count + 1):
                team_a = team_b = None
                status = "waiting"
                if r == 1:
                    idx = (m - 1) * 2
                    team_a = teams[idx]["id"] if idx < len(teams) else None
                    team_b = teams[idx + 1]["id"] if idx + 1 < len(teams) else None
                    if team_a and not team_b:
                        status = "bye"
                    elif not team_a and not team_b:
                        status = "void"
                await db.execute(
                    "INSERT INTO tournament_matches(tournament_id,round_no,match_no,team_a_id,team_b_id,status,match_kind,best_of) "
                    "VALUES(?,?,?,?,?,?, 'main', ?)",
                    (tid, r, m, team_a, team_b, status, best_of),
                )
        await _mark_empty_bracket_slots(db, tid, rounds)
        now = int(time.time())
        cur = await db.execute(
            "UPDATE tournaments SET status='ongoing',started_at=?,bracket_created_at=? WHERE id=? AND status='open'",
            (now, now, tid),
        )
        if cur.rowcount != 1:
            await db.rollback()
            raise ValueError("Турнир уже запущен или закрыт")
        await db.commit()
    # Все неодобренные заявки закрываются вместе с регистрацией; они не должны
    # оставаться pending после перехода турнира в ongoing.
    await _close_pending_tournament_applications(bot, tid)
    # Автоматически проталкиваем команды, которым достался bye.
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id,round_no,match_no,team_a_id,team_b_id FROM tournament_matches WHERE tournament_id=? AND status='bye'", (tid,))
        byes = await cur.fetchall()
    for mid, rnd, no, a, b in byes:
        await _advance_winner(tid, rnd, no, int(a or b), bot=bot)
    # Турнир уже переведён в ongoing до обработки bye, чтобы автоматическое
    # продвижение могло корректно завершить и финальный матч/ветку.


async def _build_mvp_poster(bot, tid: int):
    """Returns (PNG bytes, caption) for the tournament MVP, or None without captured K/D/A."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT user_id,nickname,SUM(kills) kills,SUM(deaths) deaths,SUM(assists) assists,COUNT(*) games "
            "FROM tournament_player_stats WHERE tournament_id=? GROUP BY user_id,nickname "
            "ORDER BY (SUM(kills)+0.5*SUM(assists)-0.5*SUM(deaths)) DESC,SUM(kills) DESC, SUM(assists) DESC LIMIT 1",
            (int(tid),))
        mvp = await cur.fetchone()
        cur = await db.execute("SELECT title FROM tournaments WHERE id=?", (int(tid),))
        title_row = await cur.fetchone()
    if not mvp or not title_row:
        return None
    stats = {
        "kills": int(mvp["kills"] or 0), "deaths": int(mvp["deaths"] or 0),
        "assists": int(mvp["assists"] or 0), "matches": int(mvp["games"] or 0),
    }
    stats["mvp_score"] = stats["kills"] + 0.5*stats["assists"] - 0.5*stats["deaths"]
    avatar = None
    try:
        import profile_images
        import bot as game_bot
        avatar = await profile_images.get_image(int(mvp["user_id"]), "avatar")
        if avatar is None:
            avatar = await game_bot.fetch_avatar(bot, int(mvp["user_id"]))
    except Exception:
        logging.exception("Не удалось получить аватар MVP турнира #%s", tid)
    from tournament_bracket_image import render_mvp_image
    image = await asyncio.to_thread(render_mvp_image, str(title_row[0]), str(mvp["nickname"]), avatar, stats)
    caption = (
        f"⭐ <b>MVP турнира: {html.escape(str(mvp['nickname']))}</b>\n"
        f"{html.escape(str(title_row[0]))}\n"
        f"K/D/A: <b>{stats['kills']}/{stats['deaths']}/{stats['assists']}</b> · "
        f"Матчей-карт: <b>{stats['matches']}</b> · MVP score: <b>{stats['mvp_score']:.1f}</b>"
    )
    return image, caption


async def _refresh_completed_tournament_mvp(bot, tid: int) -> bool:
    """Обновляет MVP после ввода статистики последней карты уже завершённого турнира."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT status,title FROM tournaments WHERE id=?", (int(tid),))
        tournament = await cur.fetchone()
        if not tournament or str(tournament["status"]) != "completed":
            return False
        cur = await db.execute(
            "SELECT user_id FROM tournament_player_stats WHERE tournament_id=? GROUP BY user_id "
            "ORDER BY (SUM(kills)+0.5*SUM(assists)-0.5*SUM(deaths)) DESC,SUM(kills) DESC,SUM(assists) DESC LIMIT 1",
            (int(tid),),
        )
        mvp_row = await cur.fetchone()
        if not mvp_row:
            return False
        mvp_id = int(mvp_row[0])
        await db.execute("UPDATE tournaments SET mvp_user_id=? WHERE id=? AND status='completed'", (mvp_id, int(tid)))
        cur = await db.execute(
            "SELECT members_json FROM tournament_teams WHERE tournament_id=? AND status='approved'", (int(tid),)
        )
        member_rows = await cur.fetchall()
        await db.commit()

    poster = await _build_mvp_poster(bot, int(tid))
    if not poster:
        return False
    image, caption = poster
    recipients: set[int] = set()
    for (raw,) in member_rows:
        try:
            recipients.update(int(uid) for uid in json.loads(raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    for uid in sorted(recipients):
        try:
            await bot.send_photo(
                uid, BufferedInputFile(image, filename=f"tournament_{tid}_mvp_updated.png"),
                caption="🔄 Обновлённая карточка MVP с учётом последней карты.\n" + caption,
            )
        except Exception:
            logging.debug("Не удалось отправить обновлённый MVP турнира #%s пользователю %s", tid, uid, exc_info=True)
    return True


async def _notify_champion_if_needed(bot, tid: int) -> bool:
    """Сохраняет призовые места и рассылает фиолетовые постеры турнира и MVP один раз."""
    if bot is None:
        return False
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT title,champion_team_id,champion_notified_at,status,prize_1,prize_2,prize_3 "
            "FROM tournaments WHERE id=?", (tid,))
        row = await cur.fetchone()
        if not row or row["status"] != "completed" or row["champion_team_id"] is None or int(row["champion_notified_at"] or 0):
            return False
        cur = await db.execute(
            "SELECT COALESCE(MAX(round_no),1) FROM tournament_matches "
            "WHERE tournament_id=? AND match_kind='main'", (tid,))
        final_round = int((await cur.fetchone())[0] or 1)
        cur = await db.execute(
            "SELECT team_a_id,team_b_id,winner_team_id,status FROM tournament_matches "
            "WHERE tournament_id=? AND match_kind='main' AND round_no=? AND match_no=1",
            (tid, final_round))
        final_match = await cur.fetchone()
        cur = await db.execute(
            "SELECT winner_team_id,status FROM tournament_matches "
            "WHERE tournament_id=? AND match_kind='third_place' LIMIT 1", (tid,))
        bronze_match = await cur.fetchone()
        cur = await db.execute(
            "SELECT user_id FROM tournament_player_stats WHERE tournament_id=? GROUP BY user_id "
            "ORDER BY (SUM(kills)+0.5*SUM(assists)-0.5*SUM(deaths)) DESC,SUM(kills) DESC LIMIT 1", (tid,))
        mvp_row = await cur.fetchone()

    first_id = int(row["champion_team_id"])
    second_id = None
    third_id = None
    if final_match and final_match["status"] == "completed" and final_match["winner_team_id"] is not None:
        second_id = int(final_match["team_b_id"] if int(final_match["winner_team_id"]) == int(final_match["team_a_id"]) else final_match["team_a_id"])
    if bronze_match and bronze_match["status"] == "completed" and bronze_match["winner_team_id"] is not None:
        third_id = int(bronze_match["winner_team_id"])
    mvp_id = int(mvp_row[0]) if mvp_row else None

    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE tournaments SET second_place_team_id=?,third_place_team_id=?,mvp_user_id=? "
            "WHERE id=? AND status='completed' AND champion_notified_at=0",
            (second_id, third_id, mvp_id, tid))
        if cur.rowcount != 1:
            return False
        await db.commit()

    placements = [
        {"place": 1, "name": await _team_name(first_id), "prize": str(row["prize_1"] or "").strip()},
    ]
    if second_id is not None:
        placements.append({"place": 2, "name": await _team_name(second_id), "prize": str(row["prize_2"] or "").strip()})
    if third_id is not None:
        placements.append({"place": 3, "name": await _team_name(third_id), "prize": str(row["prize_3"] or "").strip()})

    medal = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = [f"🏆 <b>Турнир завершён!</b> {html.escape(str(row['title']))}", ""]
    for item in placements:
        lines.append(f"{medal[item['place']]} <b>{item['place']} место:</b> {html.escape(item['name'])}"
                     + (f" · Приз: {html.escape(item['prize'])}" if item['prize'] and item['prize'] != "—" else ""))
    if mvp_id:
        lines.append("\n⭐ MVP турнира доступен в карточке завершённого турнира.")
    await _notify_tournament_teams(bot, tid, "\n".join(lines))

    # Финальные изображения отправляются всем участникам одобренных команд.
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT members_json FROM tournament_teams WHERE tournament_id=? AND status='approved'", (tid,))
        member_rows = await cur.fetchall()
    recipients = set()
    for (raw,) in member_rows:
        try:
            recipients.update(int(uid) for uid in json.loads(raw))
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    try:
        from tournament_bracket_image import render_podium_image
        podium = await asyncio.to_thread(render_podium_image, str(row["title"]), placements)
        for uid in sorted(recipients):
            try:
                await bot.send_photo(uid, BufferedInputFile(podium, filename=f"tournament_{tid}_podium.png"),
                                     caption=f"🏆 Итоги турнира <b>{html.escape(str(row['title']))}</b>")
            except Exception:
                logging.debug("Не удалось отправить podium турнира #%s пользователю %s", tid, uid, exc_info=True)
    except Exception:
        logging.exception("Не удалось создать podium poster для турнира #%s", tid)

    if mvp_id:
        try:
            mvp_poster = await _build_mvp_poster(bot, tid)
            if mvp_poster:
                mvp_image, mvp_caption = mvp_poster
                for uid in sorted(recipients):
                    try:
                        await bot.send_photo(uid, BufferedInputFile(mvp_image, filename=f"tournament_{tid}_mvp.png"), caption=mvp_caption)
                    except Exception:
                        logging.debug("Не удалось отправить MVP poster турнира #%s пользователю %s", tid, uid, exc_info=True)
        except Exception:
            logging.exception("Не удалось создать MVP poster для турнира #%s", tid)

    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE tournaments SET champion_notified_at=? "
            "WHERE id=? AND status='completed' AND champion_notified_at=0",
            (int(time.time()), tid))
        await db.commit()
    return True

async def _advance_winner(tid: int, round_no: int, match_no: int, winner_id: int, bot=None) -> bool:
    """Идемпотентно продвигает победителя, создаёт матч за 3 место и завершает турнир после финала."""
    advance_bye = None
    champion = False
    bronze_created = False
    changed = False
    champion_id = None
    bronze_pair = None
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT id,status,winner_team_id,team_a_id,team_b_id,match_kind FROM tournament_matches "
            "WHERE tournament_id=? AND round_no=? AND match_no=?", (tid, round_no, match_no)
        )
        source = await cur.fetchone()
        if not source or source[1] not in ("completed", "bye"):
            await db.rollback()
            return False
        kind = str(source[5] or "main")
        # Points are recorded after the transaction below using a unique ledger key.
        points_match_id = int(source[0])
        points_team_a = int(source[3]) if source[3] is not None else None
        points_team_b = int(source[4]) if source[4] is not None else None
        if int(winner_id) not in {int(x) for x in source[3:5] if x is not None}:
            await db.rollback()
            logging.error("Tournament #%s: winner %s is not in match %s/%s", tid, winner_id, round_no, match_no)
            return False
        if source[2] is not None and int(source[2]) != int(winner_id):
            await db.rollback()
            logging.error("Tournament #%s: conflict while advancing winner in round %s match %s", tid, round_no, match_no)
            return False
        if source[2] is None:
            cur = await db.execute(
                "UPDATE tournament_matches SET winner_team_id=? WHERE id=? AND winner_team_id IS NULL",
                (winner_id, source[0]),
            )
            changed = cur.rowcount == 1

        cur = await db.execute(
            "SELECT COALESCE(MAX(round_no),1) FROM tournament_matches WHERE tournament_id=? AND match_kind='main'", (tid,)
        )
        max_round = int((await cur.fetchone())[0] or 1)

        if kind == "third_place":
            # Матч за бронзу не продвигает команду в основной сетке. Если старый
            # финал уже был завершён до патча, завершаем турнир только теперь.
            cur = await db.execute(
                "SELECT winner_team_id,status FROM tournament_matches WHERE tournament_id=? AND match_kind='main' AND round_no=? AND match_no=1",
                (tid, max_round),
            )
            final_row = await cur.fetchone()
            if final_row and final_row[1] == "completed" and final_row[0] is not None:
                cur = await db.execute(
                    "UPDATE tournaments SET status='completed',finished_at=?,champion_team_id=? "
                    "WHERE id=? AND status='ongoing'",
                    (int(time.time()), int(final_row[0]), tid),
                )
                champion = cur.rowcount == 1
                champion_id = int(final_row[0])
            await db.commit()
        elif int(round_no) >= max_round:
            cur = await db.execute(
                "SELECT status FROM tournament_matches WHERE tournament_id=? AND match_kind='third_place' LIMIT 1", (tid,)
            )
            bronze = await cur.fetchone()
            bronze_done = not bronze or bronze[0] == "completed"
            if bronze_done:
                cur = await db.execute(
                    "UPDATE tournaments SET status='completed',finished_at=?,champion_team_id=? "
                    "WHERE id=? AND status='ongoing'", (int(time.time()), winner_id, tid)
                )
                champion = cur.rowcount == 1
                champion_id = int(winner_id)
                changed = changed or champion
            await db.commit()
        else:
            next_no = (match_no + 1) // 2
            cur = await db.execute(
                "SELECT id,team_a_id,team_b_id,status FROM tournament_matches "
                "WHERE tournament_id=? AND round_no=? AND match_no=? AND match_kind='main'",
                (tid, round_no + 1, next_no),
            )
            nxt = await cur.fetchone()
            if not nxt:
                await db.rollback()
                return False
            col = "team_a_id" if match_no % 2 == 1 else "team_b_id"
            slot_index = 1 if col == "team_a_id" else 2
            existing = nxt[slot_index]
            if existing is not None and int(existing) != int(winner_id):
                await db.rollback()
                logging.error("Tournament #%s: next bracket slot conflict for winner %s", tid, winner_id)
                return False
            if existing is None:
                cur = await db.execute(
                    f"UPDATE tournament_matches SET {col}=? WHERE id=? AND {col} IS NULL",
                    (winner_id, nxt[0]),
                )
                changed = changed or cur.rowcount == 1
            a = winner_id if col == "team_a_id" else nxt[1]
            b = winner_id if col == "team_b_id" else nxt[2]
            sibling_no = match_no + 1 if match_no % 2 == 1 else match_no - 1
            cur = await db.execute(
                "SELECT status FROM tournament_matches WHERE tournament_id=? AND round_no=? AND match_no=? AND match_kind='main'",
                (tid, round_no, sibling_no),
            )
            sibling = await cur.fetchone()
            if sibling and sibling[0] == "void" and ((a is None) != (b is None)):
                survivor = int(a or b)
                if nxt[3] == "waiting":
                    cur = await db.execute(
                        "UPDATE tournament_matches SET winner_team_id=?,status='bye' "
                        "WHERE id=? AND status='waiting' AND winner_team_id IS NULL", (survivor, nxt[0])
                    )
                    changed = changed or cur.rowcount == 1
                    if cur.rowcount == 1:
                        advance_bye = (round_no + 1, next_no, survivor)
                elif nxt[3] == "bye" and nxt[2] is not None and int(nxt[2]) == survivor:
                    advance_bye = (round_no + 1, next_no, survivor)

            # После обеих полуфинальных игр назначаем матч за 3 место.
            # Он занимает отдельный match_no=2 в последнем раунде и не мешает финалу.
            if int(round_no) == max_round - 1 and max_round >= 2:
                cur = await db.execute(
                    "SELECT match_no,team_a_id,team_b_id,winner_team_id,status FROM tournament_matches "
                    "WHERE tournament_id=? AND match_kind='main' AND round_no=? ORDER BY match_no",
                    (tid, round_no),
                )
                semis = await cur.fetchall()
                played_semis = [r for r in semis if r[1] is not None and r[2] is not None
                                and r[3] is not None and r[4] == 'completed']
                if len(played_semis) == 2:
                    loser_ids = []
                    for semi in played_semis:
                        loser_ids.append(int(semi[2] if int(semi[3]) == int(semi[1]) else semi[1]))
                    if len(set(loser_ids)) == 2:
                        cur = await db.execute(
                            "SELECT series_format FROM tournaments WHERE id=?", (tid,)
                        )
                        fmt_row = await cur.fetchone()
                        bronze_best_of = {"bo1": 1, "bo3": 3, "bo5": 5}.get(str(fmt_row[0]).lower(), 1) if fmt_row else 1
                        cur = await db.execute(
                            "INSERT OR IGNORE INTO tournament_matches(tournament_id,round_no,match_no,team_a_id,team_b_id,status,match_kind,best_of) "
                            "VALUES(?,?,2,?,?,'waiting','third_place',?)",
                            (tid, max_round, loser_ids[0], loser_ids[1], bronze_best_of),
                        )
                        bronze_created = cur.rowcount == 1
                        bronze_pair = (loser_ids[0], loser_ids[1])
            await db.commit()

    if champion and bot is not None:
        await _notify_champion_if_needed(bot, tid)
    if bronze_created and bot is not None and bronze_pair:
        first_name = await _team_name(bronze_pair[0])
        second_name = await _team_name(bronze_pair[1])
        await _notify_tournament_teams(
            bot, tid,
            f"🥉 <b>Назначен матч за 3 место</b>: {html.escape(first_name)} vs {html.escape(second_name)}. "
            "После его завершения откроется финал за 1–2 место."
        )
        for aid in admin.admin_ids():
            with contextlib.suppress(Exception):
                await bot.send_message(aid, f"🥉 Турнир #{tid}: создан матч за 3 место — {first_name} vs {second_name}.")
    if kind == "third_place" and bot is not None:
        bronze_name = await _team_name(int(winner_id))
        await _notify_tournament_teams(
            bot, tid,
            f"🥉 Матч за 3 место завершён. Бронзовый призёр: <b>{html.escape(bronze_name)}</b>. Теперь можно запускать финал."
        )
    # Clan ranking ledger: one +3/-2 event per played match, protected by UNIQUE event_key.
    if points_team_a is not None and points_team_b is not None:
        try:
            import clans as clan_module
            await clan_module.award_tournament_match_points(tid, points_match_id, points_team_a, points_team_b, int(winner_id))
        except Exception:
            logging.exception("Не удалось начислить клановые очки за турнирный матч #%s", points_match_id)
    if champion and champion_id is not None:
        try:
            import clans as clan_module
            await clan_module.award_tournament_champion(tid, int(champion_id))
        except Exception:
            logging.exception("Не удалось начислить бонус чемпиону турнира #%s", tid)
    if advance_bye:
        child_changed = await _advance_winner(tid, *advance_bye, bot=bot)
        changed = changed or child_changed
    return changed


async def recover_brackets(bot=None) -> int:
    """Доводит сетки турниров до согласованного состояния после падения бота.

    Запуск идемпотентен: повторно записанные результаты не продвигают команду дважды.
    Также исправляет старые пустые ветки сеток, созданных до патча bye/void.
    Ошибка одной сетки не должна останавливать запуск самого бота.
    """
    repaired = 0
    # Совместимость с предыдущей версией: там сетка могла сохраниться в
    # состоянии ready и ждать отдельного нажатия. Теперь созданная сетка
    # запускается автоматически, поэтому безопасно продолжаем такие турниры.
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT id FROM tournaments WHERE status='ready' ORDER BY id")
        ready_ids = [int(row[0]) for row in await cur.fetchall()]
        for ready_id in ready_ids:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute(
                "SELECT COUNT(*) FROM tournament_matches WHERE tournament_id=?", (ready_id,)
            )
            has_matches = int((await cur.fetchone())[0]) > 0
            cur = await db.execute(
                "SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=? AND status='approved'", (ready_id,)
            )
            enough_teams = int((await cur.fetchone())[0]) >= 2
            if has_matches and enough_teams:
                now = int(time.time())
                await db.execute(
                    "UPDATE tournaments SET status='ongoing',started_at=CASE WHEN started_at=0 THEN ? ELSE started_at END "
                    "WHERE id=? AND status='ready'", (now, ready_id)
                )
            await db.commit()
        cur = await db.execute("SELECT id FROM tournaments WHERE status='ongoing' ORDER BY id")
        tournament_ids = [int(row[0]) for row in await cur.fetchall()]
    for tid in tournament_ids:
        try:
            await _close_pending_tournament_applications(bot, tid)
            async with aiosqlite.connect(DB_PATH) as db:
                cur = await db.execute("SELECT MAX(round_no) FROM tournament_matches WHERE tournament_id=? AND match_kind='main'", (tid,))
                rounds = int((await cur.fetchone())[0] or 1)
                await db.execute("BEGIN IMMEDIATE")
                await _mark_empty_bracket_slots(db, tid, rounds)
                await db.commit()
            # Повторяем до тех пор, пока появляются новые продвижения/bye.
            for _ in range(max(2, rounds + 1)):
                async with aiosqlite.connect(DB_PATH) as db:
                    cur = await db.execute(
                        "SELECT round_no,match_no,winner_team_id,team_a_id,team_b_id,status "
                        "FROM tournament_matches WHERE tournament_id=? AND match_kind='main' AND status IN ('completed','bye') "
                        "ORDER BY round_no,match_no", (tid,)
                    )
                    sources = await cur.fetchall()
                changed = False
                for rnd, no, winner, team_a, team_b, status in sources:
                    winner_id = winner or (team_a or team_b)
                    if winner_id is None:
                        continue
                    changed = await _advance_winner(tid, int(rnd), int(no), int(winner_id), bot=bot) or changed
                if not changed:
                    break
                repaired += 1
        except Exception:
            logging.exception("Не удалось восстановить сетку турнира #%s; запуск бота продолжается", tid)
    if bot is not None:
        # Повторно отправляем стартовые уведомления для турниров, которые успели
        # перейти в ongoing, но бот завершился до установки launch_notified_at.
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT id FROM tournaments WHERE status='ongoing' AND launch_notified_at=0 ORDER BY id"
            )
            unannounced_ids = [int(row[0]) for row in await cur.fetchall()]
        for tid in unannounced_ids:
            try:
                await notify_tournament_start(bot, tid)
            except Exception:
                logging.exception("Не удалось восстановить стартовые уведомления турнира #%s", tid)

        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute(
                "SELECT id FROM tournaments WHERE status='completed' AND champion_team_id IS NOT NULL AND champion_notified_at=0 ORDER BY id"
            )
            completed_ids = [int(row[0]) for row in await cur.fetchall()]
        for tid in completed_ids:
            try:
                await _notify_champion_if_needed(bot, tid)
            except Exception:
                logging.exception("Не удалось отправить уведомление о победителе турнира #%s", tid)
    return repaired


@router.callback_query(F.data.regexp(r"^tadmin:bracket:\d+$"))
async def admin_bracket(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    tid = int(call.data.split(":")[2])
    await _send_bracket_photo(call.bot, call.message.chat.id, tid, admin_view=True)
    await call.answer()


async def _team_name(team_id: int | None) -> str:
    if team_id is None:
        return "—"
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT name FROM tournament_teams WHERE id=?", (team_id,))
        row = await cur.fetchone()
    return str(row[0]) if row else "—"


async def _render_bracket_png(tid: int) -> str:
    """Build the dynamic violet bracket PNG from the current database state."""
    tr = await _get_tournament(tid)
    if not tr:
        raise ValueError("Турнир не найден")
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM tournament_matches WHERE tournament_id=? ORDER BY round_no,match_no,match_kind",
            (tid,),
        )
        matches = [dict(r) for r in await cur.fetchall()]
        team_ids = sorted({int(x) for m in matches for x in (m.get("team_a_id"), m.get("team_b_id")) if x is not None})
        teams = {}
        if team_ids:
            marks = ",".join("?" for _ in team_ids)
            cur = await db.execute(f"SELECT id,name FROM tournament_teams WHERE id IN ({marks})", tuple(team_ids))
            teams = {int(r[0]): str(r[1]) for r in await cur.fetchall()}
    from tournament_bracket_image import render_bracket_image
    output = Path(__file__).resolve().parent / "assets" / "tournaments" / f"bracket_{int(tid)}.png"
    return await asyncio.to_thread(
        render_bracket_image,
        str(tr["title"]), _mode_name(int(tr["mode_size"])), matches, teams, str(output),
    )


async def _send_bracket_photo(bot, chat_id: int, tid: int, admin_view: bool = False):
    """Send the live bracket as a purple image above its caption and controls."""
    text, kb = await bracket_text(tid, admin_view=admin_view)
    tr = await _get_tournament(tid)
    caption = (
        f"🏆 <b>{html.escape(str(tr['title']))}</b>\n"
        f"{_mode_name(int(tr['mode_size']))} · {_status_name(str(tr['status']))}\n"
        f"Aki faceit | StandRazval"
    ) if tr else text[:900]
    try:
        path = await _render_bracket_png(tid)
        return await bot.send_photo(chat_id, FSInputFile(path), caption=caption[:1024], reply_markup=kb)
    except Exception:
        logging.exception("Не удалось сформировать/отправить изображение сетки турнира #%s", tid)
        return await bot.send_message(chat_id, text, reply_markup=kb)


async def bracket_text(tid: int, admin_view: bool = False):
    tr = await _get_tournament(tid)
    if not tr:
        return "Турнир не найден.", InlineKeyboardMarkup(inline_keyboard=[])
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM tournament_matches WHERE tournament_id=? ORDER BY round_no,match_no,match_kind", (tid,)
        )
        rows = [dict(r) for r in await cur.fetchall()]
    team_ids = sorted({int(x) for r in rows for x in (r.get("team_a_id"), r.get("team_b_id")) if x is not None})
    names = {}
    if team_ids:
        async with aiosqlite.connect(DB_PATH) as db:
            marks = ",".join("?" for _ in team_ids)
            cur = await db.execute(f"SELECT id,name FROM tournament_teams WHERE id IN ({marks})", tuple(team_ids))
            names = {int(r[0]): str(r[1]) for r in await cur.fetchall()}

    def team_name(team_id):
        return "—" if team_id is None else names.get(int(team_id), f"Команда #{team_id}")

    main_rows = [r for r in rows if str(r.get("match_kind") or "main") == "main"]
    bronze_rows = [r for r in rows if str(r.get("match_kind") or "") == "third_place"]
    max_round = max((int(r["round_no"]) for r in main_rows), default=1)
    bronze_pending = any(str(r["status"]) not in ("completed", "bye", "void") for r in bronze_rows)
    lines = [f"🏆 <b>{html.escape(str(tr['title']))}</b> · {_mode_name(int(tr['mode_size']))}",
             f"Формат: {str(tr.get('series_format') or 'bo1').upper()} · финал BO5", ""]
    buttons = []

    def add_admin_action(row, a, b):
        status = str(row["status"])
        match_id = int(row["id"])
        is_main_final = str(row.get("match_kind") or "main") == "main" and int(row["round_no"]) == max_round
        if status == "waiting" and row.get("team_a_id") and row.get("team_b_id"):
            if is_main_final and bronze_pending:
                lines.append("🔒 Финал откроется после матча за 3 место.")
            else:
                tag = "🥉 3 место" if row.get("match_kind") == "third_place" else "▶️ Подтвердить матч"
                buttons.append([InlineKeyboardButton(text=f"{tag}: {a[:13]} / {b[:13]}", callback_data=f"tadmin:matchstart:{match_id}")])
        elif status == "waiting_next":
            buttons.append([InlineKeyboardButton(text=f"🎮 Следующая карта: {a[:12]} / {b[:12]}", callback_data=f"tadmin:nextgame:{match_id}")])
        elif status == "review":
            buttons.append([InlineKeyboardButton(text=f"📸 Проверить скрин: {a[:12]} / {b[:12]}", callback_data=f"tadmin:review:{match_id}")])
        elif status == "confirming":
            lines.append("⏳ Ожидается подтверждение капитанов / игроков (300 секунд).")
        elif status == "playing":
            lines.append("🎮 Матч идёт, ожидается скриншот хоста.")

    if not rows:
        lines.append("Сетка ещё не создана." if tr["status"] == "open" else "Сетка пока недоступна.")
    else:
        for rnd in range(1, max_round + 1):
            count_round = [r for r in main_rows if int(r["round_no"]) == rnd]
            title = "Финал за 1–2 место" if rnd == max_round else ("Полуфинал" if rnd == max_round - 1 else f"Раунд {rnd}")
            lines.append(f"\n<b>{title}</b>")
            for row in sorted(count_round, key=lambda x: int(x["match_no"])):
                a = team_name(row.get("team_a_id")); b = team_name(row.get("team_b_id"))
                wins_a, wins_b = int(row.get("wins_a") or 0), int(row.get("wins_b") or 0)
                score = f" · {wins_a}:{wins_b}" if wins_a or wins_b else (
                    f" · {row['score_a']}:{row['score_b']}" if row.get("score_a") is not None else ""
                )
                winner = " 🏆" if row.get("winner_team_id") else ""
                lines.append(f"#{row['match_no']} · {html.escape(a)} vs {html.escape(b)}{score}{winner}")
                if admin_view and tr["status"] == "ongoing":
                    add_admin_action(row, a, b)
        for row in bronze_rows:
            a = team_name(row.get("team_a_id")); b = team_name(row.get("team_b_id"))
            wins_a, wins_b = int(row.get("wins_a") or 0), int(row.get("wins_b") or 0)
            score = f" · {wins_a}:{wins_b}" if wins_a or wins_b else (
                f" · {row['score_a']}:{row['score_b']}" if row.get("score_a") is not None else ""
            )
            lines.append(f"\n<b>Матч за 3 место</b>\n{html.escape(a)} vs {html.escape(b)}{score}")
            if admin_view and tr["status"] == "ongoing":
                add_admin_action(row, a, b)

    if admin_view:
        if tr["status"] == "ready":
            buttons.insert(0, [InlineKeyboardButton(text="🚀 Запустить турнир", callback_data=f"tadmin:start:{tid}")])
        buttons.append([InlineKeyboardButton(text="⬅️ К турниру", callback_data=f"tadmin:open:{tid}")])
    else:
        buttons.append([InlineKeyboardButton(text="⬅️ К турнирам", callback_data="menu:tournaments")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


@router.callback_query(F.data.regexp(r"^tadmin:result:\d+$"))
async def tournament_result_start(call: CallbackQuery, state: FSMContext):
    """Backward-compatible old button: it now starts the 300-second ready-check."""
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return
    mid = int(call.data.split(":")[2])
    ok, text = await start_match_confirmation(call.bot, mid)
    await call.answer(text, show_alert=not ok)
    if ok:
        info = await _match_participants(mid)
        if info:
            await _send_bracket_photo(call.bot, call.message.chat.id, int(info[0]["tournament_id"]), admin_view=True)


@router.message(TournamentFlow.result, F.text)
async def tournament_result_save(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Прямой ввод результата отключён. Запусти матч из сетки: игроки должны подтвердить его за 300 секунд, а после игры администратор проверит скриншот хоста.")


@router.callback_query(F.data.regexp(r"^tadmin:cancel:\d+$"))
async def cancel_tournament(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Нет доступа", show_alert=True)
        return

    tid = int(call.data.split(":")[2])
    # The bracket is immutable after generation, so this is the complete set of
    # per-match locks that must be serialized against a concurrent Veto launch.
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT id FROM tournament_matches WHERE tournament_id=? ORDER BY id", (tid,))
        match_ids = [int(row[0]) for row in await cur.fetchall()]

    locks = [_match_launch_lock(mid) for mid in match_ids]
    acquired = []
    changed = False
    title = f"#{tid}"
    game_ids: set[int] = set()
    try:
        for lock in locks:
            await lock.acquire()
            acquired.append(lock)

        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("BEGIN IMMEDIATE")
            cur = await db.execute("SELECT title,status FROM tournaments WHERE id=?", (tid,))
            tournament = await cur.fetchone()
            if not tournament or str(tournament[1]) not in ("open", "ready", "ongoing"):
                await db.rollback()
            else:
                title = str(tournament[0])
                cur = await db.execute(
                    "SELECT game_match_id FROM tournament_matches WHERE tournament_id=? AND game_match_id IS NOT NULL",
                    (tid,),
                )
                game_ids.update(int(row[0]) for row in await cur.fetchall() if row[0] is not None)
                cur = await db.execute(
                    "SELECT game_match_id FROM tournament_match_games "
                    "WHERE tournament_match_id IN (SELECT id FROM tournament_matches WHERE tournament_id=?) "
                    "AND game_match_id IS NOT NULL AND status IN ('playing','review')",
                    (tid,),
                )
                game_ids.update(int(row[0]) for row in await cur.fetchall() if row[0] is not None)

                cur = await db.execute(
                    "UPDATE tournaments SET status='cancelled',finished_at=? "
                    "WHERE id=? AND status IN ('open','ready','ongoing')",
                    (int(time.time()), tid),
                )
                changed = cur.rowcount == 1
                if changed:
                    await db.execute(
                        "UPDATE tournament_matches SET status='cancelled',ready_deadline=0,ready_json='{}',game_match_id=NULL "
                        "WHERE tournament_id=? AND status IN ('waiting','confirming','playing','review','waiting_next')",
                        (tid,),
                    )
                    await db.execute(
                        "UPDATE tournament_match_games SET status='aborted' "
                        "WHERE tournament_match_id IN (SELECT id FROM tournament_matches WHERE tournament_id=?) "
                        "AND status IN ('playing','review')",
                        (tid,),
                    )
                await db.commit()

        if changed:
            # Stop ready-check timers; identity checks in their finally blocks
            # ensure an old timer cannot remove a newer task for the same match.
            for mid in match_ids:
                task = _ready_tasks.pop(mid, None)
                if task is not None and task is not asyncio.current_task():
                    task.cancel()

            import mapveto
            import bot as game_bot

            # Include Veto IDs even if a crash happened before game_match_id was
            # linked to tournament_matches. discard() also removes persisted rows.
            for veto in list(mapveto.vetos.values()):
                if int(getattr(veto, "tournament_match_id", 0) or 0) in set(match_ids):
                    game_ids.add(int(veto.match_id))
            for game_id in sorted(game_ids):
                with contextlib.suppress(Exception):
                    await mapveto.discard(game_id)

            # Only clear locks belonging to this tournament's games; do not unlock
            # players who happen to be playing an unrelated matchmaking game.
            for uid, lock in list(game_bot.match_locks.items()):
                if int(getattr(lock, "match_id", 0) or 0) in game_ids:
                    game_bot.match_locks.pop(int(uid), None)

            with contextlib.suppress(Exception):
                await _notify_tournament_teams(
                    call.bot, tid,
                    f"❌ Турнир <b>{html.escape(title)}</b> отменён администратором. Активные матчи и ожидания остановлены.",
                    statuses=("approved", "pending"),
                )
    finally:
        for lock in reversed(acquired):
            lock.release()

    await call.answer("Турнир отменён и активные матчи остановлены." if changed else "Турнир уже завершён или отменён.", show_alert=not changed)
    await admin_home(call.bot, call.message.chat.id, call.message.message_id)


async def admin_open_tournament_refresh(call: CallbackQuery, tid: int):
    # Avoids a second callback; renders the updated admin tournament card.
    tr = await _get_tournament(tid)
    teams = await _teams(tid)
    approved = sum(r["status"] == "approved" for r in teams)
    pending = sum(r["status"] == "pending" for r in teams)
    text = f"🏆 <b>#{tid} {html.escape(tr['title'])}</b>\nРежим: {_mode_name(tr['mode_size'])}\nСтатус: {_status_name(tr['status'])}\nКоманды: {approved}/{tr['max_teams']} · заявки: {pending}\nПриз: {html.escape(tr['prize'])}\nСтарт: {html.escape(tr['schedule'])}"
    rows = []
    if tr["status"] == "open":
        rows += [[InlineKeyboardButton(text="📨 Заявки команд", callback_data=f"tadmin:requests:{tid}")],
                 [InlineKeyboardButton(text="🔀 Создать сетку", callback_data=f"tadmin:generate:{tid}")]]
    if tr["status"] == "ready":
        rows += [[InlineKeyboardButton(text="🚀 Запустить турнир", callback_data=f"tadmin:start:{tid}")],
                 [InlineKeyboardButton(text="⚔️ Проверить сетку", callback_data=f"tadmin:bracket:{tid}")]]
    if tr["status"] == "ongoing":
        rows += [[InlineKeyboardButton(text="⚔️ Матчи сетки", callback_data=f"tadmin:bracket:{tid}")]]
        if not int(tr.get("launch_notified_at", 0) or 0):
            rows += [[InlineKeyboardButton(text="🚀 Запустить / объявить старт", callback_data=f"tadmin:start:{tid}")]]
    if tr["status"] == "completed":
        rows += [[InlineKeyboardButton(text="⚔️ Итоговая сетка", callback_data=f"tadmin:bracket:{tid}")]]
    if tr["status"] in ("ongoing", "ready", "open"):
        rows += [[InlineKeyboardButton(text="🚫 Отменить турнир", callback_data=f"tadmin:cancel:{tid}")]]
    rows.append([InlineKeyboardButton(text="⬅️ К турнирам", callback_data="adm:tournaments")])
    await admin.edit(call.bot, call.message.chat.id, call.message.message_id, text, InlineKeyboardMarkup(inline_keyboard=rows))


async def _show_public_tournaments(call: CallbackQuery, category: str = "upcoming", edit: bool = False):
    category = category if category in {"upcoming", "current", "completed"} else "upcoming"
    status_sql = {"upcoming": "status IN ('open','ready')", "current": "status='ongoing'", "completed": "status='completed'"}[category]
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            f"SELECT id,title,mode_size,prize,status,schedule FROM tournaments WHERE {status_sql} ORDER BY COALESCE(event_at_ts,0) DESC,id DESC LIMIT 20")
        rows = [dict(r) for r in await cur.fetchall()]
    labels = {"upcoming": "🕒 Предстоящие", "current": "⚔️ Текущие", "completed": "🏁 Завершённые"}
    lines = ["🏆 <b>Турниры Aki faceit</b>", f"<b>{labels[category]}</b>", ""]
    buttons = [[
        InlineKeyboardButton(text=("🔹 " if category == key else "") + label, callback_data=f"tournament:list:{key}")
        for key, label in (("upcoming", "Предстоящие"), ("current", "Текущие"), ("completed", "Завершённые"))
    ]]
    for tr in rows:
        lines.append(f"#{tr['id']} · <b>{html.escape(str(tr['title']))}</b> · {_mode_name(int(tr['mode_size']))} · {_status_name(str(tr['status']))}\nПриз: {html.escape(str(tr['prize']))} · {html.escape(str(tr['schedule']))}")
        buttons.append([InlineKeyboardButton(text=f"Открыть #{tr['id']} · {str(tr['title'])[:25]}", callback_data=f"tournament:open:{tr['id']}")])
    if not rows:
        empty = {"upcoming": "Предстоящих турниров пока нет.", "current": "Сейчас нет активных турниров.", "completed": "Завершённых турниров пока нет."}
        lines.append(empty[category])
    lang = await i18n.get_lang(call.from_user.id)
    buttons.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="play:back")])
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    if edit:
        try:
            await call.message.edit_text("\n\n".join(lines), reply_markup=markup)
        except Exception:
            await call.message.answer("\n\n".join(lines), reply_markup=markup)
    else:
        await call.message.answer("\n\n".join(lines), reply_markup=markup)


@router.callback_query(F.data == "menu:tournaments")
async def public_tournaments(call: CallbackQuery):
    await _show_public_tournaments(call, "upcoming", edit=False)
    await call.answer()


@router.callback_query(F.data.regexp(r"^tournament:list:(upcoming|current|completed)$"))
async def public_tournament_list_tab(call: CallbackQuery):
    category = call.data.split(":")[2]
    await _show_public_tournaments(call, category, edit=True)
    await call.answer()


@router.callback_query(F.data.regexp(r"^tournament:open:\d+$"))
async def public_tournament_open(call: CallbackQuery, state: FSMContext):
    # Кнопка открытия карточки также служит безопасной отменой незавершённого выбора состава.
    await state.clear()
    tid = int(call.data.split(":")[2])
    tr = await _get_tournament(tid)
    if not tr:
        await call.answer("Турнир не найден", show_alert=True)
        return
    teams = await _teams(tid, "approved")
    pending = await _teams(tid, "pending")
    text = [f"🏆 <b>{html.escape(tr['title'])}</b>", f"Режим: {_mode_name(tr['mode_size'])}",
            f"Статус: {_status_name(tr['status'])}", f"Приз: {html.escape(tr['prize'])}", f"Начало: {html.escape(tr['schedule'])}",
            f"Команды: {len(teams)}/{tr['max_teams']} · заявок на проверке: {len(pending)}", ""]
    if tr["status"] == "completed" and tr.get("champion_team_id"):
        champion_name = await _team_name(int(tr["champion_team_id"]))
        text.append(f"🥇 1 место: <b>{html.escape(champion_name)}</b>")
        if tr.get("second_place_team_id"):
            second_name = await _team_name(int(tr["second_place_team_id"]))
            text.append(f"🥈 2 место: <b>{html.escape(second_name)}</b>")
        if tr.get("third_place_team_id"):
            third_name = await _team_name(int(tr["third_place_team_id"]))
            text.append(f"🥉 3 место: <b>{html.escape(third_name)}</b>")
    for idx, team in enumerate(teams, 1):
        text.append(f"{idx}. {html.escape(team['name'])}")
    buttons = []
    if tr["status"] == "open" and (len(teams) + len(pending)) < tr["max_teams"]:
        reg_label = "📝 Зарегистрироваться" if int(tr["mode_size"]) == 1 else "📝 Подать заявку клана"
        buttons.append([InlineKeyboardButton(text=reg_label, callback_data=f"tournament:register:{tid}")])
    if tr["status"] in ("ready", "ongoing", "completed"):
        buttons.append([InlineKeyboardButton(text="🔀 Сетка турнира", callback_data=f"tournament:bracket:{tid}")])
    if tr["status"] == "completed" and tr.get("mvp_user_id"):
        buttons.append([InlineKeyboardButton(text="⭐ MVP турнира", callback_data=f"tournament:mvp:{tid}")])
    buttons.append([InlineKeyboardButton(text="⬅️ К турнирам", callback_data="menu:tournaments")])
    await call.message.edit_text("\n".join(text), reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await call.answer()


@router.callback_query(F.data.regexp(r"^tournament:mvp:\d+$"))
async def public_tournament_mvp(call: CallbackQuery):
    tid = int(call.data.split(":")[2])
    tr = await _get_tournament(tid)
    if not tr or tr.get("status") != "completed" or not tr.get("mvp_user_id"):
        await call.answer("Статистика MVP для этого турнира ещё не собрана.", show_alert=True)
        return
    image = await _build_mvp_poster(call.bot, tid)
    if not image:
        await call.answer("Для MVP пока нет подтверждённой статистики.", show_alert=True)
        return
    poster, caption = image
    await call.message.answer_photo(BufferedInputFile(poster, filename=f"tournament_{tid}_mvp.png"), caption=caption)
    await call.answer()


def _substitute_count(mode_size: int) -> int:
    return {2: 1, 4: 2, 5: 3}.get(mode_size, 0)


def _member_label(member: dict) -> str:
    return f"{member['nickname']} · {member['game_id']}"


def _roster_picker_keyboard(tid: int, stage: str, members: list[dict], selected: list[int],
                           required: int, captain_id: int | None = None) -> InlineKeyboardMarkup:
    buttons = []
    for member in members:
        uid = int(member["user_id"])
        if stage == "starter" and uid == captain_id:
            continue
        mark = "✅ " if uid in selected else "➕ "
        buttons.append([InlineKeyboardButton(
            text=(mark + _member_label(member))[:60],
            callback_data=f"tournament:{stage}:{tid}:{uid}",
        )])
    if len(selected) == required:
        action = "startersdone" if stage == "starter" else "subsdone"
        label = "✅ Основной состав готов" if stage == "starter" else "📨 Отправить заявку"
        buttons.append([InlineKeyboardButton(text=label, callback_data=f"tournament:{action}:{tid}")])
    buttons.append([InlineKeyboardButton(text="❌ Отмена", callback_data=f"tournament:open:{tid}")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


async def _render_starter_picker(target, state: FSMContext, tid: int) -> None:
    data = await state.get_data()
    mode = int(data["mode_size"])
    members = data["members"]
    selected = [int(x) for x in data.get("starters", [])]
    captain_id = int(data["captain_user_id"])
    text = (
        f"🏆 <b>{html.escape(data['tournament_title'])}</b>\n"
        f"Клан: <b>[{html.escape(data['clan_tag'])}] {html.escape(data['clan_name'])}</b>\n\n"
        f"Выбери основной состав: <b>{len(selected)}/{mode}</b>.\n"
        "Капитан уже выбран и входит в основной состав."
    )
    kb = _roster_picker_keyboard(tid, "starter", members, selected, mode, captain_id)
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


async def _render_sub_picker(target, state: FSMContext, tid: int) -> None:
    data = await state.get_data()
    required = _substitute_count(int(data["mode_size"]))
    selected = [int(x) for x in data.get("substitutes", [])]
    text = (
        f"🏆 <b>{html.escape(data['tournament_title'])}</b>\n"
        f"Основной состав: {len(data.get('starters', []))} игроков.\n\n"
        f"Теперь выбери запасных: <b>{len(selected)}/{required}</b>."
    )
    starters = {int(x) for x in data.get("starters", [])}
    eligible_members = [m for m in data["members"] if int(m["user_id"]) not in starters]
    kb = _roster_picker_keyboard(tid, "sub", eligible_members, selected, required)
    if isinstance(target, CallbackQuery):
        await target.message.edit_text(text, reply_markup=kb)
    else:
        await target.answer(text, reply_markup=kb)


@router.callback_query(F.data.regexp(r"^tournament:register:\d+$"))
async def register_team_start(call: CallbackQuery, state: FSMContext):
    await state.clear()
    tid = int(call.data.split(":")[2])
    tr = await _get_tournament(tid)
    if not tr or tr["status"] != "open":
        await call.answer("Регистрация закрыта", show_alert=True)
        return
    if int(tr["mode_size"]) == 1:
        await call.answer("Режим 1v1 отключён. Регистрация недоступна.", show_alert=True)
        return

    clan = await clans.get_clan_for_user(call.from_user.id)
    if not clan:
        await call.answer("Для командного турнира сначала создай клан или вступи в него", show_alert=True)
        return
    if int(clan["owner_user_id"]) != call.from_user.id and clan.get("role") != "coleader":
        await call.answer("Заявку на турнир подают капитан и солидеры клана", show_alert=True)
        return
    members = await clans.get_clan_members(int(clan["id"]))
    required = int(tr["mode_size"]) + _substitute_count(int(tr["mode_size"]))
    if len(members) < required:
        await call.answer(
            f"Для режима {_mode_name(int(tr['mode_size']))} нужно минимум {required} участников в клане: "
            f"{tr['mode_size']} основных и {_substitute_count(int(tr['mode_size']))} запасных.",
            show_alert=True,
        )
        return
    await state.clear()
    await state.set_state(TournamentFlow.roster_captain)
    await state.update_data(
        tournament_id=tid,
        tournament_title=tr["title"],
        mode_size=int(tr["mode_size"]),
        clan_id=int(clan["id"]),
        clan_name=clan["name"],
        clan_tag=clan["tag"],
        clan_avatar_file_id=clan.get("avatar_file_id"),
        members=[{k: member[k] for k in ("user_id", "nickname", "game_id")} for member in members],
    )
    buttons = [[InlineKeyboardButton(
        text=("👑 " + _member_label(member))[:60],
        callback_data=f"tournament:captain:{tid}:{int(member['user_id'])}",
    )] for member in members]
    buttons.append([InlineKeyboardButton(text="❌ Отмена", callback_data=f"tournament:open:{tid}")])
    await call.message.answer(
        f"🏆 <b>{html.escape(tr['title'])}</b>\n"
        f"Клан: <b>[{html.escape(clan['tag'])}] {html.escape(clan['name'])}</b>\n\n"
        "Выбери капитана команды. Капитан будет играть в основном составе.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await call.answer()


async def register_solo_for_tournament(call: CallbackQuery, tid: int, tr: dict) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT nickname,game_id FROM players WHERE user_id=?", (call.from_user.id,))
        player = await cur.fetchone()
        if not player:
            await db.rollback()
            await call.answer("Сначала зарегистрируйся в Aki faceit через /start", show_alert=True)
            return
        cur = await db.execute("SELECT status,max_teams FROM tournaments WHERE id=?", (tid,))
        current = await cur.fetchone()
        if not current or current["status"] != "open":
            await db.rollback()
            await call.answer("Регистрация закрыта", show_alert=True)
            return
        cur = await db.execute(
            "SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=? AND status IN ('pending','approved')", (tid,)
        )
        if int((await cur.fetchone())[0]) >= int(current["max_teams"]):
            await db.rollback()
            await call.answer("Все места уже заняты", show_alert=True)
            return
        cur = await db.execute("SELECT members_json FROM tournament_teams WHERE tournament_id=? AND status IN ('pending','approved')", (tid,))
        already_registered = False
        for (raw_members,) in await cur.fetchall():
            try:
                already_registered = call.from_user.id in {int(x) for x in json.loads(raw_members)}
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if already_registered:
                break
        if already_registered:
            await db.rollback()
            await call.answer("Ты уже зарегистрирован в этом турнире", show_alert=True)
            return
        name = str(player["nickname"])
        try:
            await db.execute(
                "INSERT INTO tournament_teams(tournament_id,name,members_json,status,created_at,captain_user_id,starters_json,substitutes_json) "
                "VALUES(?,?,?,'pending',?,?,?, '[]')",
                (tid, name, json.dumps([call.from_user.id]), int(time.time()), call.from_user.id, json.dumps([call.from_user.id])),
            )
        except aiosqlite.IntegrityError:
            await db.rollback()
            await call.answer("Ты уже подал заявку или ник уже используется", show_alert=True)
            return
        await db.commit()
    await call.message.answer(
        f"✅ Заявка на турнир <b>{html.escape(tr['title'])}</b> отправлена.\n"
        f"Твоя команда: <b>{html.escape(name)}</b> · игровой ID <code>{html.escape(player['game_id'])}</code>.\n"
        "После проверки администратора появишься в сетке."
    )
    for aid in admin.admin_ids():
        try:
            await call.bot.send_message(aid, f"📨 Заявка 1v1 на турнир #{tid}: <b>{html.escape(name)}</b> · <code>{html.escape(player['game_id'])}</code>")
        except TelegramAPIError:
            pass
    await call.answer("Заявка отправлена")


@router.callback_query(F.data.regexp(r"^tournament:captain:\d+:\d+$"))
async def tournament_pick_captain(call: CallbackQuery, state: FSMContext):
    if await state.get_state() != TournamentFlow.roster_captain.state:
        await call.answer("Шаг выбора капитана уже завершён", show_alert=True)
        return
    _, _, raw_tid, raw_uid = call.data.split(":")
    tid, uid = int(raw_tid), int(raw_uid)
    data = await state.get_data()
    if int(data.get("tournament_id", 0)) != tid or uid not in {int(m["user_id"]) for m in data.get("members", [])}:
        await call.answer("Игрок не входит в состав клана", show_alert=True)
        return
    await state.update_data(captain_user_id=uid, starters=[uid], substitutes=[])
    await state.set_state(TournamentFlow.roster_starters)
    await _render_starter_picker(call, state, tid)
    await call.answer()


@router.callback_query(F.data.regexp(r"^tournament:starter:\d+:\d+$"))
async def tournament_toggle_starter(call: CallbackQuery, state: FSMContext):
    if await state.get_state() != TournamentFlow.roster_starters.state:
        await call.answer("Сейчас нельзя менять основной состав", show_alert=True)
        return
    _, _, raw_tid, raw_uid = call.data.split(":")
    tid, uid = int(raw_tid), int(raw_uid)
    data = await state.get_data()
    if int(data.get("tournament_id", 0)) != tid:
        await call.answer("Заявка устарела", show_alert=True)
        return
    members = {int(m["user_id"]) for m in data.get("members", [])}
    if uid not in members or uid == int(data["captain_user_id"]):
        await call.answer("Нельзя выбрать этого игрока", show_alert=True)
        return
    selected = [int(x) for x in data.get("starters", [])]
    required = int(data["mode_size"])
    if uid in selected:
        selected.remove(uid)
    elif len(selected) < required:
        selected.append(uid)
    else:
        await call.answer(f"В основном составе уже {required} игроков", show_alert=True)
        return
    await state.update_data(starters=selected)
    await _render_starter_picker(call, state, tid)
    await call.answer(f"Основной состав: {len(selected)}/{required}")


@router.callback_query(F.data.regexp(r"^tournament:startersdone:\d+$"))
async def tournament_starters_done(call: CallbackQuery, state: FSMContext):
    tid = int(call.data.split(":")[2])
    data = await state.get_data()
    if await state.get_state() != TournamentFlow.roster_starters.state or int(data.get("tournament_id", 0)) != tid:
        await call.answer("Шаг устарел", show_alert=True)
        return
    if len(data.get("starters", [])) != int(data["mode_size"]):
        await call.answer("Сначала выбери точное количество основных игроков", show_alert=True)
        return
    await state.set_state(TournamentFlow.roster_substitutes)
    await _render_sub_picker(call, state, tid)
    await call.answer()


@router.callback_query(F.data.regexp(r"^tournament:sub:\d+:\d+$"))
async def tournament_toggle_substitute(call: CallbackQuery, state: FSMContext):
    if await state.get_state() != TournamentFlow.roster_substitutes.state:
        await call.answer("Сейчас нельзя менять запасных", show_alert=True)
        return
    _, _, raw_tid, raw_uid = call.data.split(":")
    tid, uid = int(raw_tid), int(raw_uid)
    data = await state.get_data()
    if int(data.get("tournament_id", 0)) != tid:
        await call.answer("Заявка устарела", show_alert=True)
        return
    members = {int(m["user_id"]) for m in data.get("members", [])}
    starters = {int(x) for x in data.get("starters", [])}
    if uid not in members or uid in starters:
        await call.answer("Игрок уже в основном составе", show_alert=True)
        return
    selected = [int(x) for x in data.get("substitutes", [])]
    required = _substitute_count(int(data["mode_size"]))
    if uid in selected:
        selected.remove(uid)
    elif len(selected) < required:
        selected.append(uid)
    else:
        await call.answer(f"В запасе уже {required} игроков", show_alert=True)
        return
    await state.update_data(substitutes=selected)
    await _render_sub_picker(call, state, tid)
    await call.answer(f"Запасные: {len(selected)}/{required}")


@router.callback_query(F.data.regexp(r"^tournament:subsdone:\d+$"))
async def tournament_substitutes_done(call: CallbackQuery, state: FSMContext):
    tid = int(call.data.split(":")[2])
    data = await state.get_data()
    if await state.get_state() != TournamentFlow.roster_substitutes.state or int(data.get("tournament_id", 0)) != tid:
        await call.answer("Шаг устарел", show_alert=True)
        return
    mode = int(data["mode_size"])
    starters = [int(x) for x in data.get("starters", [])]
    substitutes = [int(x) for x in data.get("substitutes", [])]
    if len(starters) != mode or len(substitutes) != _substitute_count(mode):
        await call.answer("Выбери полные основной состав и запасных", show_alert=True)
        return
    roster = starters + substitutes
    if len(set(roster)) != len(roster):
        await call.answer("Один игрок выбран дважды", show_alert=True)
        return

    tid = int(data["tournament_id"])
    clan_id = int(data["clan_id"])
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT status,max_teams FROM tournaments WHERE id=?", (tid,))
        tournament = await cur.fetchone()
        cur = await db.execute("SELECT id,name,tag,owner_user_id,avatar_file_id FROM clans WHERE id=?", (clan_id,))
        clan = await cur.fetchone()
        cur = await db.execute("SELECT role FROM clan_members WHERE clan_id=? AND user_id=?", (clan_id, call.from_user.id)) if clan else None
        member_role_row = await cur.fetchone() if cur else None
        if not tournament or tournament["status"] != "open" or not clan or (int(clan["owner_user_id"]) != call.from_user.id and (not member_role_row or member_role_row[0] != "coleader")):
            await db.rollback()
            await state.clear()
            await call.answer("Регистрация закрыта или права капитана изменились", show_alert=True)
            return
        marks = ",".join("?" for _ in roster)
        cur = await db.execute(f"SELECT user_id FROM clan_members WHERE clan_id=? AND user_id IN ({marks})", (clan_id, *roster))
        current_members = {int(r[0]) for r in await cur.fetchall()}
        if current_members != set(roster):
            await db.rollback()
            await state.clear()
            await call.answer("Состав клана изменился. Начни заявку заново.", show_alert=True)
            return
        cur = await db.execute(f"SELECT user_id FROM players WHERE user_id IN ({marks})", roster)
        registered = {int(r[0]) for r in await cur.fetchall()}
        if registered != set(roster):
            await db.rollback()
            await state.clear()
            await call.answer("Кто-то из состава больше не зарегистрирован в Aki faceit", show_alert=True)
            return
        cur = await db.execute(
            "SELECT members_json FROM tournament_teams WHERE tournament_id=? AND status IN ('pending','approved')", (tid,)
        )
        already = set()
        for (raw,) in await cur.fetchall():
            try:
                already.update(int(x) for x in json.loads(raw))
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
        if already.intersection(roster):
            await db.rollback()
            await call.answer("Один из выбранных игроков уже участвует в этом турнире", show_alert=True)
            return
        cur = await db.execute(
            "SELECT COUNT(*) FROM tournament_teams WHERE tournament_id=? AND status IN ('pending','approved')", (tid,)
        )
        if int((await cur.fetchone())[0]) >= int(tournament["max_teams"]):
            await db.rollback()
            await call.answer("Лимит команд турнира уже достигнут", show_alert=True)
            return
        team_name = f"[{clan['tag']}] {clan['name']}"
        try:
            await db.execute(
                "INSERT INTO tournament_teams(tournament_id,name,members_json,status,created_at,clan_id,clan_tag,"
                "captain_user_id,starters_json,substitutes_json,avatar_file_id) "
                "VALUES(?,?,?,'pending',?,?,?,?,?,?,?)",
                (tid, team_name, json.dumps(roster), now, clan_id, clan["tag"], int(data["captain_user_id"]),
                 json.dumps(starters), json.dumps(substitutes), clan["avatar_file_id"]),
            )
        except aiosqlite.IntegrityError:
            await db.rollback()
            await call.answer("Этот клан уже подал заявку в турнир", show_alert=True)
            return
        await db.commit()

    await state.clear()
    await call.message.answer(
        f"✅ Заявка клана <b>{html.escape(team_name)}</b> отправлена на проверку.\n"
        f"Основной состав: {len(starters)} игроков. Запасные: {len(substitutes)}.\n"
        "После одобрения администратора команда появится в турнирной сетке."
    )
    captain_name = next((m["nickname"] for m in data["members"] if int(m["user_id"]) == int(data["captain_user_id"])), "—")
    summary = (
        f"📨 Заявка в турнир #{tid}: <b>{html.escape(team_name)}</b>\n"
        f"Капитан: {html.escape(captain_name)}\nОсновной состав: {', '.join(map(str, starters))}\n"
        f"Запасные: {', '.join(map(str, substitutes))}"
    )
    for aid in admin.admin_ids():
        try:
            await call.bot.send_message(aid, summary)
        except TelegramAPIError:
            pass
    await call.answer("Заявка отправлена")


@router.callback_query(F.data.regexp(r"^tournament:bracket:\d+$"))
async def public_bracket(call: CallbackQuery):
    tid = int(call.data.split(":")[2])
    await _send_bracket_photo(call.bot, call.message.chat.id, tid, admin_view=False)
    await call.answer()
