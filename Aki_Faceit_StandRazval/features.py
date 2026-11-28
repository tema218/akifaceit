"""Дополнительные игровые функции Aki faceit: сезоны, достижения и уведомления.

Сезон длится календарные три месяца (Q1/Q2/Q3/Q4). Достижения строятся только
по подтверждённым матчам из matches/finished_matches, поэтому черновики и отмены
не дают прогресс.
"""
from __future__ import annotations

import asyncio
import html
import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import aiosqlite
from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from shop import DB_PATH
import i18n
from i18n import t

router = Router()
SEASON_TZ = ZoneInfo("Europe/Amsterdam")

# code: (RU title, RU description, EN title, EN description)
ACHIEVEMENTS = {
    "kills_30_match": ("30 kills", "Сделать 30 убийств за один подтверждённый матч.", "30 kills", "Get 30 kills in one approved match."),
    "kills_50_match": ("50 kills", "Сделать 50 убийств за один подтверждённый матч.", "50 kills", "Get 50 kills in one approved match."),
    "kills_250": ("Фраггер", "Набрать 250 убийств суммарно.", "Fragger", "Reach 250 total kills."),
    "kills_500": ("Машина для убийств", "Набрать 500 убийств суммарно.", "Killing Machine", "Reach 500 total kills."),
    "kills_1000": ("Легенда фрагов", "Набрать 1000 убийств суммарно.", "Frag Legend", "Reach 1,000 total kills."),
    "first_win": ("Первая победа", "Одержать первую победу.", "First Win", "Win your first match."),
    "wins_10": ("Победитель", "Одержать 10 побед.", "Winner", "Win 10 matches."),
    "wins_50": ("Опытный боец", "Одержать 50 побед.", "Experienced Fighter", "Win 50 matches."),
    "wins_100": ("Чемпион", "Одержать 100 побед.", "Champion", "Win 100 matches."),
    "matches_10": ("Новичок", "Сыграть 10 матчей.", "Rookie", "Play 10 matches."),
    "matches_100": ("Ветеран", "Сыграть 100 матчей.", "Veteran", "Play 100 matches."),
    "matches_500": ("Легенда", "Сыграть 500 матчей.", "Legend", "Play 500 matches."),
    "streak_5": ("На волне", "Выиграть 5 матчей подряд.", "On a Roll", "Win 5 matches in a row."),
    "streak_10": ("Неудержимый", "Выиграть 10 матчей подряд.", "Unstoppable", "Win 10 matches in a row."),
    "assists_100": ("Командный игрок", "Набрать 100 ассистов.", "Team Player", "Reach 100 assists."),
    "master_2v2": ("Мастер союзников", "Одержать 25 побед в режиме 2v2.", "Allies Master", "Win 25 matches in 2v2."),
    "master_4v4": ("Мастер 4v4", "Одержать 25 побед в режиме 4v4.", "4v4 Master", "Win 25 matches in 4v4."),
    "master_5v5": ("Мастер 5v5", "Одержать 25 побед в режиме 5v5.", "5v5 Master", "Win 25 matches in 5v5."),
    "all_maps": ("Картограф", "Сыграть хотя бы по одному матчу на всех пяти картах.", "Cartographer", "Play at least one match on all five maps."),
}

# Значки показываются в профиле без подписи. Символы используются как
# совместимые монохромные глифы, а emoji — в списке достижений и настройках.
ACHIEVEMENT_EMOJI = {
    "kills_30_match": "🎯", "kills_50_match": "🔥", "kills_250": "💥",
    "kills_500": "☠️", "kills_1000": "👑", "first_win": "🏆",
    "wins_10": "🥇", "wins_50": "🥈", "wins_100": "🥉",
    "matches_10": "🎮", "matches_100": "⚡", "matches_500": "🌟",
    "streak_5": "🚀", "streak_10": "💎", "assists_100": "🤝",
    "master_2v2": "🛡️", "master_4v4": "⚔️", "master_5v5": "🐺",
    "all_maps": "🗺️",
}
ACHIEVEMENT_GLYPH = {
    "kills_30_match": "◎", "kills_50_match": "✦", "kills_250": "✧",
    "kills_500": "☠", "kills_1000": "♛", "first_win": "★",
    "wins_10": "♜", "wins_50": "♞", "wins_100": "♕",
    "matches_10": "◈", "matches_100": "⚡", "matches_500": "✪",
    "streak_5": "➶", "streak_10": "◆", "assists_100": "♧",
    "master_2v2": "⛨", "master_4v4": "⚔", "master_5v5": "♟",
    "all_maps": "⌖",
}

PREFS = {
    "match_results": ("Результаты матчей", "Match results"),
    "achievements": ("Новые достижения", "New achievements"),
    "mvp": ("MVP матча", "Match MVP"),
    "tournaments": ("Турниры", "Tournaments"),
    "seasons": ("Сезоны", "Seasons"),
    "penalties": ("Наказания за неявку", "No-show penalties"),
}


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("PRAGMA table_info(players)")
        cols = {r[1] for r in await cur.fetchall()}
        for col, ddl in (
            ("match_cooldown_until", "INTEGER NOT NULL DEFAULT 0"),
            ("match_cooldown_reason", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in cols:
                await db.execute(f"ALTER TABLE players ADD COLUMN {col} {ddl}")

        cur = await db.execute("PRAGMA table_info(matches)")
        match_cols = {r[1] for r in await cur.fetchall()}
        if "season_key" not in match_cols:
            await db.execute("ALTER TABLE matches ADD COLUMN season_key TEXT")
        if "is_mvp" not in match_cols:
            await db.execute("ALTER TABLE matches ADD COLUMN is_mvp INTEGER NOT NULL DEFAULT 0")
        if "finished_match_id" not in match_cols:
            await db.execute("ALTER TABLE matches ADD COLUMN finished_match_id INTEGER")

        cur = await db.execute("PRAGMA table_info(finished_matches)")
        fm_cols = {r[1] for r in await cur.fetchall()}
        if "mvp_user_id" not in fm_cols:
            await db.execute("ALTER TABLE finished_matches ADD COLUMN mvp_user_id INTEGER")
        if "mvp_score" not in fm_cols:
            await db.execute("ALTER TABLE finished_matches ADD COLUMN mvp_score INTEGER")

        await db.execute("""CREATE TABLE IF NOT EXISTS notification_prefs (
            user_id INTEGER PRIMARY KEY,
            match_results INTEGER NOT NULL DEFAULT 1,
            achievements INTEGER NOT NULL DEFAULT 1,
            mvp INTEGER NOT NULL DEFAULT 1,
            tournaments INTEGER NOT NULL DEFAULT 1,
            seasons INTEGER NOT NULL DEFAULT 1,
            penalties INTEGER NOT NULL DEFAULT 1
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS player_achievements (
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            unlocked_at INTEGER NOT NULL,
            match_id INTEGER,
            PRIMARY KEY (user_id, code)
        )""")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_player_achievements_user ON player_achievements(user_id, unlocked_at DESC)")
        await db.execute("""CREATE TABLE IF NOT EXISTS profile_achievement_badges (
            user_id INTEGER NOT NULL,
            code TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(user_id,code)
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS match_misses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            match_id INTEGER NOT NULL DEFAULT 0,
            reason TEXT NOT NULL,
            strikes_30d INTEGER NOT NULL DEFAULT 1,
            cooldown_until INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_match_misses_user_created ON match_misses(user_id, created_at DESC)")
        await db.execute("""CREATE TABLE IF NOT EXISTS seasons (
            season_key TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            starts_at INTEGER NOT NULL,
            ends_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL,
            announced_at INTEGER NOT NULL DEFAULT 0,
            finished_notified_at INTEGER NOT NULL DEFAULT 0
        )""")
        cur = await db.execute("PRAGMA table_info(seasons)")
        season_cols = {r[1] for r in await cur.fetchall()}
        if "finished_notified_at" not in season_cols:
            await db.execute("ALTER TABLE seasons ADD COLUMN finished_notified_at INTEGER NOT NULL DEFAULT 0")

        # Привязываем старую историю к кварталам Амстердама. played_at в старых
        # записях сформирован SQLite в UTC, поэтому переводим timestamp в SEASON_TZ.
        cur = await db.execute("SELECT id,played_at FROM matches WHERE season_key IS NULL OR season_key='' ")
        old_rows = await cur.fetchall()
        updates = []
        for match_id, played_at in old_rows:
            try:
                stamp = datetime.strptime(str(played_at), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                local = stamp.astimezone(SEASON_TZ)
                season_key = f"{local.year}-Q{((local.month - 1) // 3) + 1}"
            except (TypeError, ValueError):
                season_key = current_season_key()
            updates.append((season_key, int(match_id)))
        if updates:
            await db.executemany("UPDATE matches SET season_key=? WHERE id=?", updates)

        # Восстанавливаем записи старых сезонов, чтобы архив и итоговые уведомления
        # работали и для матчей, сыгранных до установки сезонной системы.
        cur = await db.execute("SELECT DISTINCT season_key FROM matches WHERE season_key IS NOT NULL AND season_key!=''")
        keys = [str(r[0]) for r in await cur.fetchall()]
        for season_key in keys:
            try:
                year_text, quarter_text = season_key.split("-Q", 1)
                year, quarter = int(year_text), int(quarter_text)
                if quarter not in (1, 2, 3, 4):
                    continue
                start_month = (quarter - 1) * 3 + 1
                start = datetime(year, start_month, 1, tzinfo=SEASON_TZ)
                end = (datetime(year + 1, 1, 1, tzinfo=SEASON_TZ) if quarter == 4
                       else datetime(year, start_month + 3, 1, tzinfo=SEASON_TZ))
                await db.execute(
                    "INSERT OR IGNORE INTO seasons(season_key,title,starts_at,ends_at,created_at) VALUES(?,?,?,?,?)",
                    (season_key, f"{year} · Q{quarter}", int(start.timestamp()), int(end.timestamp()), int(time.time())),
                )
            except (TypeError, ValueError):
                logging.warning("Пропущен некорректный ключ сезона %r", season_key)
        await db.commit()
    await ensure_current_season()


def quarter_info(now: datetime | None = None) -> tuple[str, str, int, int]:
    """Календарные сезоны по 3 месяца в часовом поясе Европы/Амстердама."""
    now = now or datetime.now(SEASON_TZ)
    if now.tzinfo is None:
        now = now.replace(tzinfo=SEASON_TZ)
    else:
        now = now.astimezone(SEASON_TZ)
    q = (now.month - 1) // 3 + 1
    start_month = (q - 1) * 3 + 1
    start = datetime(now.year, start_month, 1, tzinfo=SEASON_TZ)
    if q == 4:
        end = datetime(now.year + 1, 1, 1, tzinfo=SEASON_TZ)
    else:
        end = datetime(now.year, start_month + 3, 1, tzinfo=SEASON_TZ)
    key = f"{now.year}-Q{q}"
    return key, f"{now.year} · Q{q}", int(start.timestamp()), int(end.timestamp())


def current_season_key() -> str:
    return quarter_info()[0]


def season_number_for_key(season_key: str) -> int:
    """Порядковый номер сезона. 2026-Q4 — сезон 1, кварталы дальше идут по порядку."""
    try:
        year_text, quarter_text = str(season_key).split("-Q", 1)
        year, quarter = int(year_text), int(quarter_text)
        anchor_year, anchor_quarter = 2026, 4
        if quarter not in (1, 2, 3, 4):
            return 1
        return max(1, (year - anchor_year) * 4 + quarter - anchor_quarter + 1)
    except (TypeError, ValueError):
        return 1


async def ensure_current_season(bot=None) -> str:
    """Создаёт текущий квартал и один раз закрывает предыдущие сезоны.

    Смена сезона происходит по календарным кварталам в Europe/Amsterdam.
    Закрытие и отметка отправки финальных уведомлений защищены транзакцией,
    чтобы параллельный часовой цикл не разослал итоги повторно.
    """
    key, title, starts, ends = quarter_info()
    now = int(time.time())
    due_seasons: list[tuple[str, str]] = []
    should_announce = False
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        await db.execute(
            "INSERT OR IGNORE INTO seasons(season_key,title,starts_at,ends_at,created_at) VALUES(?,?,?,?,?)",
            (key, title, starts, ends, now),
        )
        cur = await db.execute("SELECT announced_at FROM seasons WHERE season_key=?", (key,))
        row = await cur.fetchone()
        if bot is not None and row and int(row[0] or 0) == 0:
            cur = await db.execute(
                "UPDATE seasons SET announced_at=? WHERE season_key=? AND announced_at=0",
                (now, key),
            )
            should_announce = cur.rowcount == 1

        if bot is not None:
            cur = await db.execute(
                "SELECT season_key,title FROM seasons WHERE ends_at<=? AND finished_notified_at=0 ORDER BY starts_at",
                (starts,),
            )
            candidates = [(str(r[0]), str(r[1])) for r in await cur.fetchall()]
            for old_key, old_title in candidates:
                cur = await db.execute(
                    "UPDATE seasons SET finished_notified_at=? WHERE season_key=? AND finished_notified_at=0",
                    (now, old_key),
                )
                if cur.rowcount == 1:
                    due_seasons.append((old_key, old_title))
        await db.commit()

    if bot is not None and due_seasons:
        for old_key, old_title in due_seasons:
            # Отдельно фиксируем рейтинг кланов и рассылаем сезонную награду.
            try:
                import clans
                await clans.close_clan_season(bot, old_key, old_title)
            except Exception:
                logging.exception("Не удалось закрыть рейтинг кланов за сезон %s", old_key)
            async with aiosqlite.connect(DB_PATH) as db:
                cur = await db.execute("SELECT DISTINCT user_id FROM matches WHERE season_key=?", (old_key,))
                participant_ids = [int(r[0]) for r in await cur.fetchall()]
            top = await season_top_for(old_key, 3)
            if top:
                top_text = "\n".join(
                    f"{i}. {html.escape(str(nick))} — {elo} ELO ({wins}/{played} побед/матчей)"
                    for i, (nick, elo, played, wins) in enumerate(top, 1)
                )
            else:
                top_text = "За сезон не было подтверждённых матчей."
            notice = (
                f"🏁 <b>Сезон {html.escape(old_title)} завершён!</b>\n\n"
                f"🏆 <b>Итоговый топ:</b>\n{top_text}\n\n"
                "Статистика сохранена в истории сезонов."
            )
            for uid in participant_ids:
                await notify(bot, uid, "seasons", notice)

    if should_announce:
        async with aiosqlite.connect(DB_PATH) as db:
            cur = await db.execute("SELECT user_id FROM players")
            user_ids = [int(r[0]) for r in await cur.fetchall()]
        text = (
            f"📅 <b>Начался новый сезон Aki faceit: {html.escape(title)}!</b>\n"
            "Длительность — 3 месяца. Сезонная статистика считается отдельно."
        )
        for uid in user_ids:
            await notify(bot, uid, "seasons", text)
    return key


async def notify(bot, user_id: int, category: str, text: str, reply_markup=None) -> bool:
    """Посылает уведомление, если соответствующий тип не выключен в настройках."""
    if category not in PREFS:
        category = "match_results"
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO notification_prefs(user_id) VALUES(?)", (user_id,))
        cur = await db.execute(f"SELECT {category} FROM notification_prefs WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
        await db.commit()
    if not row or not row[0]:
        return False
    try:
        await bot.send_message(user_id, text, reply_markup=reply_markup)
        return True
    except TelegramAPIError:
        logging.info("Не удалось отправить уведомление %s игроку %s", category, user_id)
        return False


async def get_notification_prefs(user_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO notification_prefs(user_id) VALUES(?)", (user_id,))
        cur = await db.execute("SELECT match_results,achievements,mvp,tournaments,seasons,penalties FROM notification_prefs WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
        await db.commit()
    return dict(zip(PREFS, [int(x) for x in row]))


async def toggle_notification(user_id: int, key: str) -> dict:
    if key not in PREFS:
        return await get_notification_prefs(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR IGNORE INTO notification_prefs(user_id) VALUES(?)", (user_id,))
        await db.execute(f"UPDATE notification_prefs SET {key}=1-{key} WHERE user_id=?", (user_id,))
        await db.commit()
    return await get_notification_prefs(user_id)


async def record_match_miss(user_id: int, match_id: int, reason: str) -> tuple[int, int]:
    """Нарастающий запрет поиска за отказ/неявку: 15м, 1ч, 6ч, затем 24ч.

    Идемпотентность: один игрок может получить только один штраф за один ready-check,
    даже если таймер и callback сработали почти одновременно.
    """
    now = int(time.time())
    windows = (15 * 60, 60 * 60, 6 * 60 * 60, 24 * 60 * 60)
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute(
            "SELECT strikes_30d,cooldown_until FROM match_misses WHERE user_id=? AND match_id=? ORDER BY id DESC LIMIT 1",
            (user_id, match_id),
        )
        existing = await cur.fetchone()
        if existing:
            await db.commit()
            return int(existing[0]), int(existing[1])
        cur = await db.execute(
            "SELECT COUNT(*) FROM match_misses WHERE user_id=? AND created_at>=?",
            (user_id, now - 30 * 86400),
        )
        count = int((await cur.fetchone())[0]) + 1
        duration = windows[min(count - 1, len(windows) - 1)]
        until = now + duration
        await db.execute(
            "INSERT INTO match_misses(user_id,match_id,reason,strikes_30d,cooldown_until,created_at) VALUES(?,?,?,?,?,?)",
            (user_id, match_id, reason, count, until, now),
        )
        await db.execute(
            "UPDATE players SET match_cooldown_until=MAX(COALESCE(match_cooldown_until,0),?), match_cooldown_reason=? WHERE user_id=?",
            (until, reason, user_id),
        )
        await db.commit()
    return count, until


async def get_match_cooldown(user_id: int) -> tuple[int, str]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COALESCE(match_cooldown_until,0), COALESCE(match_cooldown_reason,'') FROM players WHERE user_id=?", (user_id,))
        row = await cur.fetchone()
    if not row:
        return 0, ""
    until, reason = int(row[0]), str(row[1] or "")
    return (until, reason) if until > int(time.time()) else (0, "")


def _achievement_state(matches: list[tuple]) -> tuple[dict, dict]:
    total_matches = len(matches)
    wins = sum(int(r[2]) for r in matches)
    kills = sum(int(r[3] or 0) for r in matches)
    assists = sum(int(r[5] or 0) for r in matches)
    # Достижение за серию побед остаётся открытым, даже если после серии был проигрыш.
    # matches приходят в порядке newest-first, поэтому для поиска максимальной серии
    # проходим историю от старых матчей к новым.
    current_streak = 0
    longest_streak = 0
    for row in reversed(matches):
        if int(row[2]):
            current_streak += 1
            longest_streak = max(longest_streak, current_streak)
        else:
            current_streak = 0
    max_match_kills = max(((int(r[3] or 0), int(r[0])) for r in matches), default=(0, 0))
    mode_wins = {2: 0, 4: 0, 5: 0}
    maps = set()
    for r in matches:
        if int(r[2]) and int(r[1]) in mode_wins:
            mode_wins[int(r[1])] += 1
        maps.add(str(r[6] or "").lower().replace(" ", ""))
    progress = {
        "kills_30_match": (max_match_kills[0], 30),
        "kills_50_match": (max_match_kills[0], 50),
        "kills_250": (kills, 250), "kills_500": (kills, 500), "kills_1000": (kills, 1000),
        "first_win": (wins, 1), "wins_10": (wins, 10), "wins_50": (wins, 50), "wins_100": (wins, 100),
        "matches_10": (total_matches, 10), "matches_100": (total_matches, 100), "matches_500": (total_matches, 500),
        "streak_5": (longest_streak, 5), "streak_10": (longest_streak, 10),
        "assists_100": (assists, 100),
        "master_2v2": (mode_wins[2], 25), "master_4v4": (mode_wins[4], 25), "master_5v5": (mode_wins[5], 25),
        "all_maps": (len(maps & {"rust", "sandstone", "province", "zone9", "sakura"}), 5),
    }
    unlocked = {code for code, (value, threshold) in progress.items() if value >= threshold}
    match_id_for_50 = max_match_kills[1] if max_match_kills[0] >= 50 else None
    extras = {"kills_50_match": match_id_for_50}
    return unlocked, progress | {"_extras": extras}


async def rebuild_player_achievements(user_id: int, bot=None) -> list[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id,mode,won,kills,deaths,assists,map,finished_match_id FROM matches WHERE user_id=? ORDER BY played_at DESC,id DESC",
            (user_id,),
        )
        matches = await cur.fetchall()
        unlocked, progress = _achievement_state(matches)
        cur = await db.execute("SELECT code FROM player_achievements WHERE user_id=?", (user_id,))
        existing = {str(r[0]) for r in await cur.fetchall()}
        newly = sorted(unlocked - existing)
        for code in unlocked:
            match_id = progress.get("_extras", {}).get(code)
            await db.execute(
                "INSERT OR IGNORE INTO player_achievements(user_id,code,unlocked_at,match_id) VALUES(?,?,?,?)",
                (user_id, code, int(time.time()), match_id),
            )
        removed = existing - unlocked
        if removed:
            await db.executemany("DELETE FROM player_achievements WHERE user_id=? AND code=?", [(user_id, c) for c in removed])
        await db.commit()
    if bot is not None:
        lang = await i18n.get_lang(user_id)
        for code in newly:
            title = ACHIEVEMENTS[code][2 if lang == "en" else 0]
            desc = ACHIEVEMENTS[code][3 if lang == "en" else 1]
            heading = "🏆 <b>New achievement!</b>" if lang == "en" else "🏆 <b>Новое достижение!</b>"
            await notify(bot, user_id, "achievements", f"{heading}\n\n<b>{html.escape(title)}</b>\n{html.escape(desc)}")
    return newly


async def recompute_for_match(fm_id: int, bot=None) -> None:
    """После корректировки/отмены матча пересобирает MVP-флаги и достижения участников."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT user_id FROM finished_match_players WHERE fm_id=?", (fm_id,))
        user_ids = [int(r[0]) for r in await cur.fetchall()]
        cur = await db.execute("SELECT user_id FROM matches WHERE finished_match_id=?", (fm_id,))
        user_ids = sorted(set(user_ids) | {int(r[0]) for r in await cur.fetchall()})
    for uid in user_ids:
        await rebuild_player_achievements(uid, bot=bot)


async def season_summary(user_id: int) -> dict:
    key = await ensure_current_season()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT title,starts_at,ends_at FROM seasons WHERE season_key=?", (key,))
        season = await cur.fetchone()
        cur = await db.execute(
            "SELECT COUNT(*),COALESCE(SUM(won),0),COALESCE(SUM(kills),0),COALESCE(SUM(deaths),0),COALESCE(SUM(assists),0),COALESCE(SUM(elo_change),0) "
            "FROM matches WHERE user_id=? AND season_key=?", (user_id, key))
        stats = await cur.fetchone()
        cur = await db.execute("SELECT COUNT(*) FROM matches WHERE user_id=? AND season_key=? AND is_mvp=1", (user_id, key))
        mvps = int((await cur.fetchone())[0])
    if not season:
        return {"title": key, "matches": 0, "wins": 0, "kills": 0, "deaths": 0, "assists": 0, "elo": 1000, "mvps": 0}
    return {"title": season[0], "starts_at": season[1], "ends_at": season[2],
            "matches": int(stats[0]), "wins": int(stats[1]), "kills": int(stats[2]),
            "deaths": int(stats[3]), "assists": int(stats[4]), "elo": max(100, 1000 + int(stats[5])), "mvps": mvps}


async def season_top_for(season_key: str, limit: int = 10) -> list[tuple]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT p.nickname, MAX(100,1000+SUM(m.elo_change)) AS season_elo, COUNT(*) AS played, "
            "SUM(m.won) AS wins FROM matches m JOIN players p ON p.user_id=m.user_id "
            "WHERE m.season_key=? GROUP BY m.user_id "
            "ORDER BY season_elo DESC,wins DESC,played DESC LIMIT ?", (season_key, limit))
        return await cur.fetchall()


async def season_top(limit: int = 10) -> list[tuple]:
    return await season_top_for(await ensure_current_season(), limit)


async def season_archive(limit: int = 8) -> list[dict]:
    """Возвращает архив завершённых кварталов вместе с топ-3 игроков."""
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT season_key,title,starts_at,ends_at FROM seasons WHERE ends_at<=? "
            "ORDER BY starts_at DESC LIMIT ?", (now, limit))
        rows = await cur.fetchall()
    archive = []
    for key, title, starts, ends in rows:
        top = await season_top_for(str(key), 3)
        archive.append({"season_key": str(key), "title": str(title), "starts_at": int(starts),
                        "ends_at": int(ends), "top": top})
    return archive


async def get_profile_achievement_badges(user_id: int) -> list[str]:
    """Returns selected, still-unlocked symbols in the user's profile-card order."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT b.code FROM profile_achievement_badges b "
            "JOIN player_achievements a ON a.user_id=b.user_id AND a.code=b.code "
            "WHERE b.user_id=? ORDER BY b.sort_order,b.code LIMIT 3", (int(user_id),))
        codes = [str(r[0]) for r in await cur.fetchall()]
    return [ACHIEVEMENT_GLYPH[c] for c in codes if c in ACHIEVEMENT_GLYPH]


async def toggle_profile_achievement_badge(user_id: int, code: str) -> tuple[bool, str]:
    """Toggle an unlocked badge; at most three may appear on the profile card."""
    if code not in ACHIEVEMENTS:
        return False, "Достижение не найдено."
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        cur = await db.execute("SELECT 1 FROM player_achievements WHERE user_id=? AND code=?", (int(user_id), code))
        if not await cur.fetchone():
            await db.rollback()
            return False, "Это достижение ещё не открыто."
        cur = await db.execute("SELECT 1 FROM profile_achievement_badges WHERE user_id=? AND code=?", (int(user_id), code))
        if await cur.fetchone():
            await db.execute("DELETE FROM profile_achievement_badges WHERE user_id=? AND code=?", (int(user_id), code))
            await db.commit()
            return True, "Значок убран из профиля."
        cur = await db.execute("SELECT COUNT(*) FROM profile_achievement_badges WHERE user_id=?", (int(user_id),))
        if int((await cur.fetchone())[0]) >= 3:
            await db.rollback()
            return False, "Можно закрепить не более трёх значков."
        cur = await db.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM profile_achievement_badges WHERE user_id=?", (int(user_id),))
        order_no = int((await cur.fetchone())[0])
        await db.execute("INSERT INTO profile_achievement_badges(user_id,code,sort_order) VALUES(?,?,?)", (int(user_id), code, order_no))
        await db.commit()
        return True, "Значок добавлен в профиль."


async def _achievements_keyboard(user_id: int, lang: str) -> InlineKeyboardMarkup:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT code FROM player_achievements WHERE user_id=?", (int(user_id),))
        unlocked = {str(r[0]) for r in await cur.fetchall()}
        cur = await db.execute("SELECT code FROM profile_achievement_badges WHERE user_id=? ORDER BY sort_order", (int(user_id),))
        selected = {str(r[0]) for r in await cur.fetchall()}
    rows = []
    for code, data in ACHIEVEMENTS.items():
        if code not in unlocked:
            continue
        title = data[0] if lang == "ru" else data[2]
        symbol = ACHIEVEMENT_EMOJI.get(code, "🏅")
        prefix = "✅" if code in selected else "➕"
        rows.append([InlineKeyboardButton(text=f"{prefix} {symbol} {title}", callback_data=f"feat:badge:{code}")])
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="feat:profile_back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def achievements_text(user_id: int) -> str:
    lang = await i18n.get_lang(user_id)
    # Подстраховка старых профилей/матчей: достижение отображается открытым сразу,
    # даже если бот был перезапущен между подтверждением результата и пересчётом.
    await rebuild_player_achievements(user_id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT code,unlocked_at FROM player_achievements WHERE user_id=? ORDER BY unlocked_at DESC", (user_id,))
        unlocked = {str(r[0]): int(r[1]) for r in await cur.fetchall()}
        cur = await db.execute("SELECT id,mode,won,kills,deaths,assists,map,finished_match_id FROM matches WHERE user_id=? ORDER BY played_at DESC,id DESC", (user_id,))
        matches = await cur.fetchall()
    _, progress = _achievement_state(matches)
    lines = ["🏆 <b>Достижения</b>" if lang == "ru" else "🏆 <b>Achievements</b>", ""]
    for code, data in ACHIEVEMENTS.items():
        title = data[0] if lang == "ru" else data[2]
        desc = data[1] if lang == "ru" else data[3]
        if code in unlocked:
            lines.append(f"✅ <b>{html.escape(title)}</b> — {html.escape(desc)}")
        else:
            value, target = progress[code]
            lines.append(f"🔒 <b>{html.escape(title)}</b> — {min(value, target)}/{target}")
    return "\n".join(lines)


def _profile_feature_kb(lang: str) -> InlineKeyboardMarkup:
    # Уведомления находятся в настройках, здесь оставлены достижения и сезон.
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🏆 Достижения" if lang == "ru" else "🏆 Achievements", callback_data="feat:achievements")],
        [InlineKeyboardButton(text="📅 Сезон" if lang == "ru" else "📅 Season", callback_data="feat:season")],
    ])


@router.callback_query(F.data == "feat:achievements")
async def open_achievements(call: CallbackQuery):
    text = await achievements_text(call.from_user.id)
    lang = await i18n.get_lang(call.from_user.id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM profile_achievement_badges WHERE user_id=?", (call.from_user.id,))
        selected = int((await cur.fetchone())[0])
    text += "\n\n<b>Значки профиля</b>\nВыбери до трёх открытых достижений — в карточке профиля будут видны только значки, без текста.\n"
    text += f"Закреплено: {selected}/3"
    await call.message.answer(text, reply_markup=await _achievements_keyboard(call.from_user.id, lang))
    await call.answer()


@router.callback_query(F.data.regexp(r"^feat:badge:[a-z0-9_]+$"))
async def toggle_achievement_badge(call: CallbackQuery):
    code = call.data.split(":", 2)[2]
    ok, notice = await toggle_profile_achievement_badge(call.from_user.id, code)
    lang = await i18n.get_lang(call.from_user.id)
    text = await achievements_text(call.from_user.id)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM profile_achievement_badges WHERE user_id=?", (call.from_user.id,))
        selected = int((await cur.fetchone())[0])
    text += "\n\n<b>Значки профиля</b>\nВыбери до трёх открытых достижений — в карточке профиля будут видны только значки, без текста.\n"
    text += f"Закреплено: {selected}/3"
    try:
        await call.message.edit_text(text, reply_markup=await _achievements_keyboard(call.from_user.id, lang))
    except Exception:
        await call.message.answer(text, reply_markup=await _achievements_keyboard(call.from_user.id, lang))
    await call.answer(notice, show_alert=not ok)


@router.callback_query(F.data == "feat:season")
async def open_season(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    s = await season_summary(call.from_user.id)
    title = html.escape(s["title"])
    until = datetime.fromtimestamp(s["ends_at"], SEASON_TZ).strftime("%d.%m.%Y") if s.get("ends_at") else "—"
    name = "Текущий сезон" if lang == "ru" else "Current season"
    top = await season_top()
    lines = [f"📅 <b>{name}: {title}</b>", f"Завершение: {until}" if lang == "ru" else f"Ends: {until}",
             f"ELO сезона: <b>{s['elo']}</b>", f"Матчи: {s['matches']} · Победы: {s['wins']}",
             f"K/D/A: {s['kills']}/{s['deaths']}/{s['assists']} · MVP: {s['mvps']}", "", "🏆 <b>Топ сезона</b>"]
    if top:
        lines += [f"{i}. {html.escape(str(nick))} · {elo} ELO · {wins}W/{played}M" for i, (nick, elo, played, wins) in enumerate(top, 1)]
    else:
        lines.append("В этом сезоне пока нет матчей." if lang == "ru" else "No matches in this season yet.")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🏁 Архив сезонов" if lang == "ru" else "🏁 Season archive", callback_data="feat:season_archive")],
        [InlineKeyboardButton(text=t(lang, "back"), callback_data="feat:profile_back")],
    ])
    await call.message.answer("\n".join(lines), reply_markup=kb)
    await call.answer()


@router.callback_query(F.data == "feat:season_archive")
async def open_season_archive(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    archive = await season_archive(8)
    lines = ["🏁 <b>Архив сезонов</b>" if lang == "ru" else "🏁 <b>Season archive</b>", ""]
    if not archive:
        lines.append("Завершённых сезонов пока нет." if lang == "ru" else "No completed seasons yet.")
    for item in archive:
        title = html.escape(item["title"])
        lines.append(f"<b>{title}</b>")
        if item["top"]:
            lines.extend(f"{i}. {html.escape(str(nick))} — {elo} ELO · {wins}/{played} W/M"
                         for i, (nick, elo, played, wins) in enumerate(item["top"], 1))
        else:
            lines.append("Нет подтверждённых матчей." if lang == "ru" else "No approved matches.")
        lines.append("")
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=t(lang, "back"), callback_data="feat:season")]])
    await call.message.answer("\n".join(lines).strip(), reply_markup=kb)
    await call.answer()


@router.callback_query(F.data == "feat:notifications")
async def open_notifications(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    prefs = await get_notification_prefs(call.from_user.id)
    rows = []
    for key, names in PREFS.items():
        label = names[0] if lang == "ru" else names[1]
        rows.append([InlineKeyboardButton(text=("✅ " if prefs[key] else "❌ ") + label, callback_data=f"feat:toggle:{key}")])
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="feat:profile_back")])
    text = "🔔 <b>Уведомления</b>\nНажимай, чтобы включать и выключать категории." if lang == "ru" else "🔔 <b>Notifications</b>\nTap to toggle categories."
    await call.message.answer(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()


@router.callback_query(F.data.regexp(r"^feat:toggle:(match_results|achievements|mvp|tournaments|seasons|penalties)$"))
async def toggle_pref(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    await toggle_notification(call.from_user.id, call.data.split(":")[2])
    prefs = await get_notification_prefs(call.from_user.id)
    rows = []
    for key, names in PREFS.items():
        label = names[0] if lang == "ru" else names[1]
        rows.append([InlineKeyboardButton(text=("✅ " if prefs[key] else "❌ ") + label, callback_data=f"feat:toggle:{key}")])
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="feat:profile_back")])
    await call.message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await call.answer()



# Helper consumed by bot.profile_kb
profile_feature_keyboard = _profile_feature_kb
