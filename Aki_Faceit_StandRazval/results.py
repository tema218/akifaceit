"""Итоги матча: скриншот от хоста -> проверка админом -> статистика в профили игроков.

Режим 1v1 (аимка) сюда не попадает: скриншот хоста просто показывается сопернику (_finish_duel), статистика не меняется.

Как это работает
  1. Матч сыгран, хост присылает боту скриншот итогов (фото или картинка файлом). Матч сразу завершается:
     игроки разблокируются, а итоги попадают в таблицу finished_matches со статусом «ждёт проверки».
  2. Админ: /admin -> «🏁 Завершённые матчи» -> выбирает матч. Видит скриншот и состав команд (с их стартовыми
     сторонами КТ / Т). Для обычных матчей и турниров 2v2/4v4/5v5 используется единая логика: после 7/9 раундов
     стороны меняются, а введённый итог CT:T переводится в счёт команд с учётом фактической стороны в конце карты.
     Затем админ вводит K/D/A каждого игрока и подтверждает результат.
  3. «✅ Занести результаты» показывает превью (ELO каждого игрока до/после). После подтверждения для каждого игрока:
     обновляются ELO, матчи, победы, убийства, смерти, ассисты (players), в историю добавляется запись (matches),
     а игроку приходит уведомление. Матч получает статус «засчитан».
     «🗑 Отклонить» — матч закрывается без статистики.
  4. Для уже засчитанного матча админ может изменить счёт матча или K/D/A любого игрока
     (с корректировкой ELO и общей статистики), либо отменить матч целиком.
  5. Все отмены матчей и изменения счёта/статистики записываются в журнал админ-панели.

ELO считается по elo.calc_elo_change (у Premium-игроков положительный итог x1,25 — по статусу на момент проверки).

Подключение (см. main() в bot.py):
    await results.init_results_db()
    results.end_match = end_match
    dp.include_router(results.admin_router)   # после admin.router
    dp.include_router(results.router)
"""
import contextlib
import html
import logging
import re
import time
from datetime import datetime, timezone

import aiosqlite
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import admin
import cleanup
import i18n
import mapveto
import features
from elo import MIN_ELO, apply_elo, calc_elo_change
from i18n import t
from shop import DB_PATH, is_premium
from match_rules import side_switch_after, sides_swapped, side_score_to_team_score

router = Router()            # хост присылает скриншот
admin_router = Router()      # проверка итогов админом
admin_router.message.filter(admin.StaffFilter())
admin_router.callback_query.filter(admin.StaffFilter())

end_match = None             # bot.py подставляет: async (bot, match_id, text_key) — завершить матч и разблокировать игроков

PER_PAGE = 8
MAX_KD = 200                 # максимум убийств / смертей у одного игрока
MAX_ROUNDS = 30              # максимум раундов у одной команды
STATUS = {"pending": "⏳ ждёт проверки", "done": "✅ засчитан", "rejected": "🗑 отклонён", "cancelled": "🚫 отменён"}
STATUS_ICON = {"pending": "⏳", "done": "✅", "rejected": "🗑", "cancelled": "🚫"}


async def drop(message: Message) -> None:
    """Удаляет служебный ввод администратора, не прерывая обработку при ошибке Telegram."""
    with contextlib.suppress(TelegramBadRequest):
        await message.delete()


class ResultFlow(StatesGroup):
    stats = State()       # ввод убийств/смертей игрока до зачёта
    score = State()       # ввод счёта матча до зачёта
    done_score = State()  # изменение счёта уже засчитанного матча
    done_stats = State()  # изменение K/D/A игрока в засчитанном матче


# ---------------------------------------------------------------- база

async def init_results_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS finished_matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                mode INTEGER NOT NULL,                 -- размер команды: 1, 2, 3, 4, 5 (3 — архивный режим)
                map TEXT NOT NULL,                     -- ключ карты из mapveto.MAPS
                host_id INTEGER NOT NULL,
                photo_id TEXT NOT NULL,                -- file_id скриншота от хоста
                side1 TEXT NOT NULL,                   -- стартовая сторона команды 1 (CT / T), у команды 2 — противоположная
                status TEXT NOT NULL DEFAULT 'pending',-- pending / done / rejected
                winner INTEGER NOT NULL DEFAULT 0,     -- 0 — не выбран, 1 или 2 — команда
                score1 INTEGER,
                score2 INTEGER,
                created_at INTEGER NOT NULL,
                source_match_id INTEGER,
                done_at INTEGER NOT NULL DEFAULT 0,
                done_by INTEGER NOT NULL DEFAULT 0
            )"""
        )
        cur = await db.execute("PRAGMA table_info(finished_matches)")
        fm_cols = {row[1] for row in await cur.fetchall()}
        if "source_match_id" not in fm_cols:
            await db.execute("ALTER TABLE finished_matches ADD COLUMN source_match_id INTEGER")
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_finished_matches_source_match "
            "ON finished_matches(source_match_id) WHERE source_match_id IS NOT NULL"
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS finished_match_players (
                fm_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                nickname TEXT NOT NULL,
                team INTEGER NOT NULL,
                kills INTEGER,
                deaths INTEGER,
                assists INTEGER,
                PRIMARY KEY (fm_id, user_id)
            )"""
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS finished_match_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fm_id INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                actor_id INTEGER NOT NULL,
                player_id INTEGER NOT NULL DEFAULT 0,
                old_value TEXT NOT NULL DEFAULT '',
                new_value TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL
            )"""
        )
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_finished_match_events_created "
            "ON finished_match_events(created_at DESC, id DESC)"
        )
        # Миграции статистики и связи с историей. finished_match_id нужен для
        # безопасного пересчёта/отмены уже засчитанных матчей из админ-панели.
        for table, ddl in (("finished_match_players", "INTEGER"), ("players", "INTEGER NOT NULL DEFAULT 0"),
                           ("matches", "INTEGER NOT NULL DEFAULT 0")):
            cur = await db.execute(f"PRAGMA table_info({table})")
            if "assists" not in {row[1] for row in await cur.fetchall()}:
                await db.execute(f"ALTER TABLE {table} ADD COLUMN assists {ddl}")

        fm_player_cols = {row[1] for row in await (await db.execute("PRAGMA table_info(finished_match_players)")).fetchall()}
        for col, ddl in (
            ("premium_at_result", "INTEGER NOT NULL DEFAULT 0"),
            ("premium_snapshot_known", "INTEGER NOT NULL DEFAULT 0"),
            ("applied_elo_change", "INTEGER"),
            ("elo_before", "INTEGER"),
        ):
            if col not in fm_player_cols:
                await db.execute(f"ALTER TABLE finished_match_players ADD COLUMN {col} {ddl}")

        match_cols = {row[1] for row in await (await db.execute("PRAGMA table_info(matches)")).fetchall()}
        if "finished_match_id" not in match_cols:
            await db.execute("ALTER TABLE matches ADD COLUMN finished_match_id INTEGER")
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_matches_finished_player "
            "ON matches(finished_match_id, user_id) WHERE finished_match_id IS NOT NULL"
        )
        await db.commit()
        await _backfill_finished_match_links(db)
        await db.commit()


async def _backfill_finished_match_links(db) -> None:
    """Аккуратно связывает старые засчитанные результаты с историей матчей.

    Если для участника найдено несколько одинаково подходящих записей, матч
    остаётся без связи: редактировать его нельзя, чтобы не испортить статистику.
    """
    db.row_factory = aiosqlite.Row
    cur = await db.execute("SELECT * FROM finished_matches WHERE status = 'done' ORDER BY id")
    finished = await cur.fetchall()
    for fm_row in finished:
        fm = dict(fm_row)
        cur = await db.execute("SELECT * FROM finished_match_players WHERE fm_id = ? ORDER BY team, rowid", (fm["id"],))
        players = [dict(r) for r in await cur.fetchall()]
        if not players:
            continue
        proposed = []
        used_ids = set()
        safe = True
        for player in players:
            cur = await db.execute(
                "SELECT id, won, kills, deaths, assists, rounds_won, rounds_lost, elo_change, played_at "
                "FROM matches WHERE finished_match_id IS NULL AND user_id = ? AND map = ? AND mode = ? "
                "AND kills = ? AND deaths = ? AND COALESCE(assists, 0) = ?",
                (player["user_id"], map_name(fm["map"]), fm["mode"], player["kills"], player["deaths"],
                 player.get("assists") or 0),
            )
            candidates = [dict(r) for r in await cur.fetchall()]
            expected_won = int(player["team"] == fm["winner"])
            if fm["score1"] is not None and fm["score2"] is not None:
                expected_rw, expected_rl = ((fm["score1"], fm["score2"]) if player["team"] == 1
                                            else (fm["score2"], fm["score1"]))
                candidates = [r for r in candidates if r["won"] == expected_won
                              and r["rounds_won"] == expected_rw and r["rounds_lost"] == expected_rl]
            else:
                candidates = [r for r in candidates if r["won"] == expected_won]
            if len(candidates) > 1 and fm.get("done_at"):
                target = datetime.fromtimestamp(fm["done_at"])
                ranked = []
                for r in candidates:
                    try:
                        stamp = datetime.strptime(r["played_at"], "%Y-%m-%d %H:%M:%S")
                        ranked.append((abs((stamp - target).total_seconds()), r))
                    except (TypeError, ValueError):
                        pass
                if ranked:
                    ranked.sort(key=lambda item: item[0])
                    if ranked[0][0] <= 900 and (len(ranked) == 1 or ranked[0][0] < ranked[1][0]):
                        candidates = [ranked[0][1]]
            if len(candidates) != 1 or candidates[0]["id"] in used_ids:
                safe = False
                break
            row = candidates[0]
            used_ids.add(row["id"])
            proposed.append((player, row))
        if not safe or len(proposed) != len(players):
            continue

        for player, history in proposed:
            rw, rl = history["rounds_won"], history["rounds_lost"]
            non_premium = calc_elo_change(bool(history["won"]), player["kills"], player["deaths"], rw, rl, False)
            premium = calc_elo_change(bool(history["won"]), player["kills"], player["deaths"], rw, rl, True)
            known = int(non_premium != premium and history["elo_change"] in (non_premium, premium))
            premium_flag = int(known and history["elo_change"] == premium)
            cur = await db.execute("SELECT elo FROM players WHERE user_id = ?", (player["user_id"],))
            player_row = await cur.fetchone()
            cur = await db.execute(
                "SELECT COALESCE(SUM(elo_change), 0) FROM matches WHERE user_id = ? AND id >= ?",
                (player["user_id"], history["id"]),
            )
            later_delta = int((await cur.fetchone())[0] or 0)
            elo_before = (int(player_row[0]) - later_delta) if player_row else None
            await db.execute("UPDATE matches SET finished_match_id = ? WHERE id = ?", (fm["id"], history["id"]))
            await db.execute(
                "UPDATE finished_match_players SET premium_at_result = ?, premium_snapshot_known = ?, "
                "applied_elo_change = ?, elo_before = ? WHERE fm_id = ? AND user_id = ?",
                (premium_flag, known, history["elo_change"], elo_before, fm["id"], player["user_id"]),
            )


async def _log_match_event(db, fm_id: int, event_type: str, actor_id: int,
                           old_value: str = "", new_value: str = "", player_id: int = 0) -> None:
    """Добавляет запись в журнал действий администраторов в той же транзакции, что и изменение."""
    await db.execute(
        "INSERT INTO finished_match_events "
        "(fm_id, event_type, actor_id, player_id, old_value, new_value, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (fm_id, event_type, actor_id, player_id, str(old_value), str(new_value), int(time.time())),
    )


async def log_active_match_cancel(match_id: int, by: int) -> None:
    """Журналирует отмену незавершённого матча из админ-панели."""
    async with aiosqlite.connect(DB_PATH) as db:
        await _log_match_event(db, 0, "active_match_cancelled", by,
                               old_value=str(match_id), new_value="cancelled")
        await db.commit()


async def load(fm_id: int):
    """(матч, [игроки]) или (None, [])."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute("SELECT * FROM finished_matches WHERE id = ?", (fm_id,))
        fm = await cur.fetchone()
        if fm is None:
            return None, []
        cur = await db.execute("SELECT * FROM finished_match_players WHERE fm_id = ? ORDER BY team, rowid", (fm_id,))
        return dict(fm), [dict(r) for r in await cur.fetchall()]


async def _load_in_transaction(db, fm_id: int):
    """Загружает матч и его игроков на уже открытом соединении/транзакции."""
    db.row_factory = aiosqlite.Row
    cur = await db.execute("SELECT * FROM finished_matches WHERE id=?", (fm_id,))
    fm = await cur.fetchone()
    if fm is None:
        return None, []
    cur = await db.execute("SELECT * FROM finished_match_players WHERE fm_id=? ORDER BY team,rowid", (fm_id,))
    return dict(fm), [dict(row) for row in await cur.fetchall()]


def _side_switch_after(mode: int) -> int | None:
    """Общая граница смены сторон, также используется обычными лобби."""
    return side_switch_after(mode)


def _sides_swapped(fm: dict) -> bool:
    score1, score2 = fm.get("score1"), fm.get("score2")
    if score1 is None or score2 is None:
        return False
    return sides_swapped(int(fm.get("mode", 0) or 0), int(score1), int(score2))


def team_side(fm: dict, team: int) -> str:
    """Сторона команды на итоговом экране, с учётом автоматической смены сторон."""
    side1 = fm["side1"]
    if _sides_swapped(fm):
        side1 = mapveto.other_side(side1)
    return side1 if team == 1 else mapveto.other_side(side1)


def map_name(key: str) -> str:
    canonical = mapveto.canonical_map_key(key)
    return mapveto.MAPS[canonical][1] if canonical in mapveto.MAPS else key


def map_label(key: str) -> str:
    canonical = mapveto.canonical_map_key(key)
    return mapveto.map_label(canonical) if canonical in mapveto.MAPS else key


# ---------------------------------------------------------------- хост присылает скриншот

def host_veto(message: Message):
    """Бан карт завершён, и это сообщение — картинка от хоста? Тогда возвращает матч (Veto), иначе None."""
    user = message.from_user
    if user is None or message.chat.type != "private":
        return None
    doc = message.document
    if not (message.photo or (doc and (doc.mime_type or "").startswith("image/"))):
        return None
    for v in mapveto.vetos.values():
        if v.done and v.map and v.host == user.id and any(p.user_id == user.id for p in v.players):
            return v
    return None


class HostPhoto(BaseFilter):
    async def __call__(self, message: Message):
        v = host_veto(message)
        return {"veto": v} if v else False


_sent: set[int] = set()      # match_id, для которых скриншот уже принят (защита от двух фото подряд)


async def save_submission(v, host_id: int, photo_id: str) -> int:
    """Сохраняет только актуальный состав Veto, исключая удалённых участников."""
    active_ids = {p.user_id for p in v.players}
    async with aiosqlite.connect(DB_PATH) as db:
        # Идемпотентность: если процесс упал после записи скриншота, повторная отправка
        # после перезапуска вернёт тот же finished_match, а не создаст дубликат.
        existing = await (await db.execute(
            "SELECT id FROM finished_matches WHERE source_match_id = ?", (v.match_id,)
        )).fetchone()
        if existing:
            return int(existing[0])
        # Дополнительная проверка в БД защищает от гонки: бан мог быть записан
        # непосредственно перед обработкой скриншота, а callback удаления ещё не завершился.
        if active_ids:
            marks = ",".join("?" for _ in active_ids)
            cur = await db.execute(
                f"SELECT user_id, COALESCE(ban_until, 0) FROM players WHERE user_id IN ({marks})",
                tuple(active_ids),
            )
            eligible_ids = {int(uid) for uid, ban_until in await cur.fetchall() if int(ban_until or 0) <= int(time.time())}
        else:
            eligible_ids = set()
        active_ids &= eligible_ids
        team_a = [p for p in v.team_a if p.user_id in active_ids]
        team_b = [p for p in v.team_b if p.user_id in active_ids]
        if host_id not in active_ids:
            raise ValueError("хост больше не входит в активный состав матча")
        if not team_a or len(team_a) != len(team_b):
            raise ValueError("составы команд изменились; такой матч нельзя засчитать")
        cur = await db.execute(
            "INSERT INTO finished_matches (mode, map, host_id, photo_id, side1, created_at, source_match_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (len(team_a), v.map, host_id, photo_id, v.sides[0], int(time.time()), v.match_id),
        )
        fm_id = cur.lastrowid
        rows = [(fm_id, p.user_id, v.nicks.get(p.user_id, str(p.user_id)), team)
                for team, players in ((1, team_a), (2, team_b)) for p in players]
        await db.executemany(
            "INSERT INTO finished_match_players (fm_id, user_id, nickname, team) VALUES (?, ?, ?, ?)", rows)
        await db.commit()
    return fm_id


@router.message(HostPhoto())
async def host_photo(message: Message, veto):
    if veto.match_id in _sent:
        return
    photo_id = message.photo[-1].file_id if message.photo else message.document.file_id
    if getattr(veto, "tournament_match_id", None) is not None:
        _sent.add(veto.match_id)
        try:
            import tournaments
            accepted = await tournaments.accept_tournament_host_photo(message, veto, photo_id)
        except Exception:
            logging.exception("results: не удалось сохранить скриншот турнира")
            accepted = False
        if not accepted:
            _sent.discard(veto.match_id)
            await cleanup.temp_reply(message, "❌ Не удалось принять скриншот турнира. Проверь, что ты хост текущей карты, и отправь ещё раз.")
        return
    _sent.add(veto.match_id)
    if veto.duel:
        await _finish_duel(message, veto)
        return
    try:
        fm_id = await save_submission(veto, message.from_user.id, photo_id)
    except Exception:
        logging.exception("results: не удалось сохранить итоги матча")
        _sent.discard(veto.match_id)
        await cleanup.temp_reply(message, "❌ Не удалось сохранить итоги. Отправь скриншот ещё раз.")
        return
    # После приёма скриншота рассылаем его всем остальным участникам этого матча.
    # Каждая отправка изолирована: один недоступный чат не мешает остальным получить фото.
    await _share_match_screenshot(message, veto, photo_id, fm_id)

    mode = veto.mode
    for aid in admin.admin_ids():
        await admin.tell(message.bot, aid, lambda L, m=mode, i=fm_id: t(L, "fm_new_admin", id=i, mode=m))
    if end_match is not None:
        await end_match(message.bot, veto.match_id, "match_result_sent")


async def _share_match_screenshot(message: Message, veto, file_id: str, fm_id: int) -> None:
    """Показывает скриншот хоста всем остальным участникам матча в их личных чатах с ботом."""
    host_id = message.from_user.id
    host_nick = html.escape(veto.nicks.get(host_id, str(host_id)))
    keyboard_cache = {}
    for player in veto.players:
        if player.user_id == host_id:
            continue  # хост уже сам отправил скриншот боту
        lang = player.lang if player.lang in ("ru", "en") else "ru"
        caption = t(lang, "match_screenshot_shared", nick=host_nick, id=fm_id)
        keyboard = keyboard_cache.setdefault(
            lang,
            InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t(lang, "back"), callback_data="profile:back")]]),
        )
        try:
            if message.photo:
                await message.bot.send_photo(player.chat_id, file_id, caption=caption, reply_markup=keyboard)
            else:
                await message.bot.send_document(player.chat_id, file_id, caption=caption, reply_markup=keyboard)
        except Exception:
            logging.exception(
                "results: не удалось отправить скриншот матча #%s игроку %s", fm_id, player.user_id
            )


async def _finish_duel(message: Message, veto) -> None:
    """1v1 (аимка): скриншот уходит сопернику, ничего не сохраняется — ни в завершённые матчи, ни в статистику."""
    host = message.from_user.id
    opp = next((p for p in veto.players if p.user_id != host), None)
    nick = html.escape(veto.nicks.get(host, str(host)))
    if end_match is not None:
        await end_match(message.bot, veto.match_id, "duel_ended")
    if opp is None:
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=t(opp.lang, "back"), callback_data="profile:back")]])
    caption = t(opp.lang, "duel_result", nick=nick)
    try:
        if message.photo:
            await message.bot.send_photo(opp.chat_id, message.photo[-1].file_id, caption=caption, reply_markup=kb)
        else:
            await message.bot.send_document(opp.chat_id, message.document.file_id, caption=caption, reply_markup=kb)
    except Exception:       # соперник заблокировал бота и т.п.
        logging.exception("results: не удалось отправить результат дуэли сопернику")


# ---------------------------------------------------------------- разбор ввода

def parse_triple(text: str, limit: int):
    """«15 7 3», «15/7/3» -> (15, 7, 3) или None."""
    m = re.fullmatch(r"\s*(\d{1,3})\s*[ /:\-,.]\s*(\d{1,3})\s*[ /:\-,.]\s*(\d{1,3})\s*", text or "")
    if not m:
        return None
    nums = tuple(int(x) for x in m.groups())
    return nums if max(nums) <= limit else None


def parse_pair(text: str, limit: int):
    """«15 7», «15/7», «15:7», «15-7» -> (15, 7) или None."""
    m = re.fullmatch(r"\s*(\d{1,3})\s*[ /:\-,.]\s*(\d{1,3})\s*", text or "")
    if not m:
        return None
    a, b = int(m.group(1)), int(m.group(2))
    return (a, b) if a <= limit and b <= limit else None


# ---------------------------------------------------------------- расчёт ELO

def calc_player(fm: dict, p: dict, old_elo: int, premium: bool) -> dict:
    won = p["team"] == fm["winner"]
    rw, rl = (fm["score1"], fm["score2"]) if p["team"] == 1 else (fm["score2"], fm["score1"])
    change = calc_elo_change(won, p["kills"], p["deaths"], rw, rl, premium)
    new = apply_elo(old_elo, change)
    return {"user_id": p["user_id"], "nickname": p["nickname"], "won": won, "kills": p["kills"], "deaths": p["deaths"],
            "assists": p["assists"] or 0, "rw": rw, "rl": rl, "old": old_elo, "new": new, "change": new - old_elo}


def missing(fm: dict, pls: list) -> list:
    """Чего не хватает для засчитывания матча."""
    lack = []
    no_stats = [
        p for p in pls
        if p.get("kills") is None or p.get("deaths") is None or p.get("assists") is None
    ]
    if no_stats:
        lack.append(f"полная статистика игроков K/D/A ({len(no_stats)})")
    if fm.get("winner") not in (1, 2):
        lack.append("победившая сторона")
    if fm.get("score1") is None or fm.get("score2") is None:
        lack.append("полный счёт матча")
    return lack


async def preview(fm: dict, pls: list) -> list:
    out = []
    async with aiosqlite.connect(DB_PATH) as db:
        for p in pls:
            cur = await db.execute("SELECT elo FROM players WHERE user_id = ?", (p["user_id"],))
            row = await cur.fetchone()
            if row is None:
                continue
            out.append((p, int(row[0])))
    return [calc_player(fm, p, elo, await is_premium(p["user_id"])) for p, elo in out]


def _mvp_points(kills: int, deaths: int, assists: int) -> int:
    """Прозрачная оценка MVP: 2 очка за убийство, 1 за ассист, -1 за смерть."""
    return kills * 2 + assists - deaths


async def _refresh_mvp_db(db, fm_id: int) -> tuple[int | None, int | None]:
    """Пересчитывает MVP по сохранённой K/D/A и синхронизирует флаг в истории."""
    cur = await db.execute(
        "SELECT user_id,kills,deaths,COALESCE(assists,0) FROM finished_match_players "
        "WHERE fm_id=? AND kills IS NOT NULL AND deaths IS NOT NULL", (fm_id,)
    )
    rows = await cur.fetchall()
    if not rows:
        winner_id = score = None
    else:
        best = max(rows, key=lambda r: (_mvp_points(int(r[1]), int(r[2]), int(r[3])),
                                        int(r[1]), int(r[3]), -int(r[2]), -int(r[0])))
        winner_id = int(best[0])
        score = _mvp_points(int(best[1]), int(best[2]), int(best[3]))
    await db.execute("UPDATE finished_matches SET mvp_user_id=?,mvp_score=? WHERE id=?",
                     (winner_id, score, fm_id))
    await db.execute("UPDATE matches SET is_mvp=CASE WHEN user_id=? THEN 1 ELSE 0 END "
                     "WHERE finished_match_id=?", (winner_id or -1, fm_id))
    return winner_id, score


async def mvp_announcement(bot, fm_id: int, only_if_mvp: bool = True) -> None:
    """Отправляет участникам карточку MVP с учётом их настроек уведомлений."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT f.mvp_user_id,p.nickname,fp.kills,fp.deaths,COALESCE(fp.assists,0) assists "
            "FROM finished_matches f LEFT JOIN players p ON p.user_id=f.mvp_user_id "
            "LEFT JOIN finished_match_players fp ON fp.fm_id=f.id AND fp.user_id=f.mvp_user_id "
            "WHERE f.id=? AND f.status='done'", (fm_id,)
        )
        mvp = await cur.fetchone()
        cur = await db.execute("SELECT user_id FROM finished_match_players WHERE fm_id=?", (fm_id,))
        recipients = [int(r[0]) for r in await cur.fetchall()]
    if not mvp or mvp["mvp_user_id"] is None:
        return
    nickname = html.escape(str(mvp["nickname"] or mvp["mvp_user_id"]))
    k, d, a = int(mvp["kills"] or 0), int(mvp["deaths"] or 0), int(mvp["assists"] or 0)
    points = _mvp_points(k, d, a)
    for uid in recipients:
        lang = await i18n.get_lang(uid)
        if lang == "en":
            text = (f"⭐ <b>Match #{fm_id} MVP: {nickname}</b>\n"
                    f"K/D/A: <b>{k}/{d}/{a}</b> · MVP points: <b>{points}</b>")
        else:
            text = (f"⭐ <b>MVP матча #{fm_id}: {nickname}</b>\n"
                    f"K/D/A: <b>{k}/{d}/{a}</b> · очки MVP: <b>{points}</b>")
        await features.notify(bot, uid, "mvp", text)


async def finalize(fm_id: int, by: int):
    """Заносит результаты в профили и связывает каждую запись истории с матчем."""
    fm, pls = await load(fm_id)
    if fm is None or fm["status"] != "pending" or missing(fm, pls):
        return None
    premium = {p["user_id"]: await is_premium(p["user_id"]) for p in pls}
    season_key = features.current_season_key()
    played_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    results = []
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "UPDATE finished_matches SET status = 'done', done_at = ?, done_by = ? WHERE id = ? AND status = 'pending'",
            (int(time.time()), by, fm_id))
        if cur.rowcount != 1:
            await db.rollback()
            return None
        for p in pls:
            cur = await db.execute("SELECT elo FROM players WHERE user_id = ?", (p["user_id"],))
            row = await cur.fetchone()
            if row is None:
                await db.rollback()
                logging.error("Cannot finalize match #%s: player %s is missing from players table", fm_id, p["user_id"])
                return None
            elo_before = int(row[0])
            r = calc_player(fm, p, elo_before, premium[p["user_id"]])
            await db.execute(
                "UPDATE players SET elo = ?, matches_played = matches_played + 1, wins = wins + ?, "
                "kills = kills + ?, deaths = deaths + ?, assists = assists + ? WHERE user_id = ?",
                (r["new"], int(r["won"]), r["kills"], r["deaths"], r["assists"], p["user_id"]))
            await db.execute(
                "UPDATE finished_match_players SET premium_at_result = ?, premium_snapshot_known = 1, "
                "applied_elo_change = ?, elo_before = ? WHERE fm_id = ? AND user_id = ?",
                (int(premium[p["user_id"]]), r["change"], elo_before, fm_id, p["user_id"]))
            await db.execute(
                "INSERT INTO matches (user_id, map, mode, won, kills, deaths, assists, rounds_won, rounds_lost, "
                "elo_change, played_at, finished_match_id, season_key, is_mvp) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (p["user_id"], map_name(fm["map"]), fm["mode"], int(r["won"]), r["kills"], r["deaths"],
                 r["assists"], r["rw"], r["rl"], r["change"], played_at, fm_id, season_key))
            results.append(r)
        mvp_user_id, mvp_score = await _refresh_mvp_db(db, fm_id)
        for item in results:
            item["is_mvp"] = int(item["user_id"]) == mvp_user_id
        await db.commit()
    return results


async def _history_for_done_match(db, fm_id: int, players: list[dict]):
    """Возвращает записи истории для каждого участника; None при неполной связи."""
    linked = []
    for player in players:
        cur = await db.execute(
            "SELECT id, won, rounds_won, rounds_lost, elo_change FROM matches "
            "WHERE finished_match_id = ? AND user_id = ?",
            (fm_id, player["user_id"]),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        linked.append((player, row))
    return linked


async def _rebuild_player_elo_from_anchor(db, user_id: int, anchor_match_id: int,
                                         anchor_elo: int, include_anchor: bool = True) -> int:
    """Повторно проигрывает ELO-историю игрока после изменения старого матча.

    Это важно, потому что MIN_ELO применяется после каждого матча. Простое
    прибавление разницы к текущему ELO даёт неверный итог, если между матчами
    игрок достигал нижнего порога. У новых матчей есть Premium snapshot; для
    старых импортированных записей используется уже сохранённое изменение ELO.
    """
    comparator = ">=" if include_anchor else ">"
    cur = await db.execute(
        "SELECT m.id,m.won,m.kills,m.deaths,m.rounds_won,m.rounds_lost,m.elo_change,"
        "m.finished_match_id,fp.premium_snapshot_known,fp.premium_at_result "
        "FROM matches m LEFT JOIN finished_match_players fp "
        "ON fp.fm_id=m.finished_match_id AND fp.user_id=m.user_id "
        f"WHERE m.user_id=? AND m.id {comparator} ? ORDER BY m.id ASC",
        (user_id, anchor_match_id),
    )
    rows = await cur.fetchall()
    current = int(anchor_elo)
    for row in rows:
        (match_id, won, kills, deaths, rounds_won, rounds_lost, stored_change,
         fm_id, premium_known, premium_at_result) = row
        if fm_id is not None and premium_known:
            raw_change = calc_elo_change(
                bool(won), int(kills or 0), int(deaths or 0),
                int(rounds_won or 0), int(rounds_lost or 0), bool(premium_at_result),
            )
        else:
            raw_change = int(stored_change or 0)
        next_elo = apply_elo(current, raw_change)
        applied = next_elo - current
        await db.execute("UPDATE matches SET elo_change=? WHERE id=?", (applied, match_id))
        if fm_id is not None:
            await db.execute(
                "UPDATE finished_match_players SET elo_before=?,applied_elo_change=? "
                "WHERE fm_id=? AND user_id=?",
                (current, applied, fm_id, user_id),
            )
        current = next_elo
    await db.execute("UPDATE players SET elo=? WHERE user_id=?", (current, user_id))
    return current


async def cancel_finished_match(fm_id: int, by: int):
    """Отменяет матч; для засчитанного матча полностью откатывает его вклад в профили."""
    changed_ids = []
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        fm, pls = await _load_in_transaction(db, fm_id)
        if fm is None or fm["status"] not in ("pending", "done"):
            await db.rollback()
            return None
        rebuild_anchors = {}
        if fm["status"] == "done":
            linked = await _history_for_done_match(db, fm_id, pls)
            if linked is None:
                raise ValueError("Для старого матча не удалось однозначно связать все записи истории. Безопасная отмена невозможна.")
            for player, history in linked:
                cur = await db.execute("SELECT elo FROM players WHERE user_id = ?", (player["user_id"],))
                if await cur.fetchone() is None:
                    raise ValueError(f"Игрок {player['user_id']} больше не найден в базе.")
                applied = player["applied_elo_change"]
                if applied is None:
                    applied = history["elo_change"]
                elo_before = player.get("elo_before")
                if elo_before is not None:
                    rebuild_anchors[int(player["user_id"])] = (int(history["id"]), int(elo_before))
                    await db.execute(
                        "UPDATE players SET matches_played = MAX(0, matches_played - 1), "
                        "wins = MAX(0, wins - ?), kills = MAX(0, kills - ?), deaths = MAX(0, deaths - ?), "
                        "assists = MAX(0, assists - ?) WHERE user_id = ?",
                        (int(bool(history["won"])), int(player["kills"] or 0),
                         int(player["deaths"] or 0), int(player["assists"] or 0), player["user_id"]),
                    )
                else:
                    # Для очень старых записей без baseline остаётся безопасный
                    # обратный вычет; новые матчи используют точный replay ниже.
                    await db.execute(
                        "UPDATE players SET elo = MAX(?, elo - ?), matches_played = MAX(0, matches_played - 1), "
                        "wins = MAX(0, wins - ?), kills = MAX(0, kills - ?), deaths = MAX(0, deaths - ?), "
                        "assists = MAX(0, assists - ?) WHERE user_id = ?",
                        (MIN_ELO, int(applied), int(bool(history["won"])), int(player["kills"] or 0),
                         int(player["deaths"] or 0), int(player["assists"] or 0), player["user_id"]),
                    )
                await db.execute("DELETE FROM matches WHERE id = ?", (history["id"],))
                changed_ids.append(player["user_id"])
        cur = await db.execute(
            "UPDATE finished_matches SET status = 'cancelled', done_at = ?, done_by = ?, mvp_user_id=NULL, mvp_score=NULL "
            "WHERE id = ? AND status IN ('pending', 'done')",
            (int(time.time()), by, fm_id),
        )
        await db.execute("UPDATE matches SET is_mvp=0 WHERE finished_match_id=?", (fm_id,))
        if cur.rowcount != 1:
            await db.rollback()
            return None
        await _log_match_event(db, fm_id, "match_cancelled", by,
                               old_value=fm["status"], new_value="cancelled")
        for uid, (match_id, elo_before) in rebuild_anchors.items():
            await _rebuild_player_elo_from_anchor(db, uid, match_id, elo_before, include_anchor=False)
        await db.commit()
    return changed_ids


async def update_finished_score(fm_id: int, ct_score: int, t_score: int, by: int):
    """Меняет счёт уже засчитанного матча и корректирует ELO/победы без дублирования статистики."""
    if ct_score == t_score or min(ct_score, t_score) < 0 or max(ct_score, t_score) > MAX_ROUNDS:
        raise ValueError("Неверный счёт. Используй разные значения от 0 до 30.")
    changed = []
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        fm, pls = await _load_in_transaction(db, fm_id)
        if fm is None or fm["status"] != "done":
            await db.rollback()
            return None
        if int(fm["mode"]) in (2, 4, 5):
            score1, score2, _swapped, _final_side = side_score_to_team_score(
                int(fm["mode"]), str(fm["side1"]), ct_score, t_score,
                require_finished_score=True,
            )
        else:
            # Совместимость с архивными режимами без смены сторон.
            score1, score2 = ((ct_score, t_score) if fm["side1"] == "CT" else (t_score, ct_score))
        winner = 1 if score1 > score2 else 2
        linked = await _history_for_done_match(db, fm_id, pls)
        if linked is None:
            raise ValueError("Для этого старого матча не удалось однозначно связать все записи истории. Изменение счёта небезопасно.")
        elo_anchors = {}
        for player, history in linked:
            user_id = player["user_id"]
            cur = await db.execute("SELECT elo FROM players WHERE user_id = ?", (user_id,))
            current_row = await cur.fetchone()
            if current_row is None:
                raise ValueError(f"Игрок {user_id} больше не найден в базе.")
            premium_known = bool(player.get("premium_snapshot_known"))
            premium_flag = bool(player.get("premium_at_result"))
            rw, rl = ((score1, score2) if player["team"] == 1 else (score2, score1))
            won = player["team"] == winner
            without_premium = calc_elo_change(won, player["kills"], player["deaths"], rw, rl, False)
            with_premium = calc_elo_change(won, player["kills"], player["deaths"], rw, rl, True)
            if not premium_known and without_premium != with_premium:
                raise ValueError("Нельзя точно определить Premium на момент старого матча. Чтобы не исказить ELO, изменение счёта запрещено.")
            new_raw = with_premium if premium_flag else without_premium
            elo_before = player.get("elo_before")
            old_applied = player.get("applied_elo_change")
            if old_applied is None:
                old_applied = history["elo_change"]
            if elo_before is None:
                cur = await db.execute(
                    "SELECT COALESCE(SUM(elo_change), 0) FROM matches WHERE user_id = ? AND id >= ?",
                    (user_id, history["id"]),
                )
                elo_before = int(current_row[0]) - int((await cur.fetchone())[0] or 0)
            elo_anchors[int(user_id)] = (int(history["id"]), int(elo_before))
            new_applied = apply_elo(int(elo_before), new_raw) - int(elo_before)
            elo_delta = new_applied - int(old_applied)
            old_won = int(bool(history["won"]))
            new_won = int(won)
            await db.execute(
                "UPDATE players SET elo = MAX(?, elo + ?), wins = MAX(0, wins + ?) WHERE user_id = ?",
                (MIN_ELO, elo_delta, new_won - old_won, user_id),
            )
            await db.execute(
                "UPDATE matches SET won = ?, rounds_won = ?, rounds_lost = ?, elo_change = ? WHERE id = ?",
                (new_won, rw, rl, new_applied, history["id"]),
            )
            await db.execute(
                "UPDATE finished_match_players SET applied_elo_change = ?, elo_before = ? WHERE fm_id = ? AND user_id = ?",
                (new_applied, int(elo_before), fm_id, user_id),
            )
            changed.append({"user_id": user_id, "won": bool(won), "old": int(current_row[0]),
                            "delta": elo_delta, "new": int(current_row[0]) + elo_delta})
        cur = await db.execute(
            "UPDATE finished_matches SET score1 = ?, score2 = ?, winner = ?, done_at = ?, done_by = ? WHERE id = ? AND status = 'done'",
            (score1, score2, winner, int(time.time()), by, fm_id),
        )
        if cur.rowcount != 1:
            await db.rollback()
            return None
        old_pair = ct_t_score(fm)
        old_text = f"{old_pair[0]}:{old_pair[1]}" if old_pair else "не указан"
        await _log_match_event(db, fm_id, "score_changed", by,
                               old_value=old_text, new_value=f"{ct_score}:{t_score}")
        rebuilt_values = {}
        for uid, (match_id, elo_before) in elo_anchors.items():
            rebuilt_values[uid] = await _rebuild_player_elo_from_anchor(
                db, uid, match_id, elo_before, include_anchor=True
            )
        await db.commit()
    for item in changed:
        item["new"] = int(rebuilt_values.get(item["user_id"], item["new"]))
        item["delta"] = item["new"] - item["old"]
    return changed


async def update_finished_player_stats(fm_id: int, user_id: int,
                                        kills: int, deaths: int, assists: int, by: int):
    """Меняет K/D/A игрока в засчитанном матче и синхронно корректирует профиль, историю и ELO."""
    values = (kills, deaths, assists)
    if min(values) < 0 or max(values) > MAX_KD:
        raise ValueError(f"Значения должны быть от 0 до {MAX_KD}.")
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("BEGIN IMMEDIATE")
        fm, pls = await _load_in_transaction(db, fm_id)
        if fm is None or fm["status"] != "done":
            await db.rollback()
            return None
        player = next((p for p in pls if int(p["user_id"]) == int(user_id)), None)
        if player is None:
            await db.rollback()
            return None
        linked = await _history_for_done_match(db, fm_id, pls)
        if linked is None:
            raise ValueError("Не удалось однозначно связать историю всех игроков этого матча. Безопасное изменение невозможно.")
        history = next((row for p, row in linked if int(p["user_id"]) == int(user_id)), None)
        if history is None:
            return None

        cur = await db.execute("SELECT elo FROM players WHERE user_id = ?", (user_id,))
        current_row = await cur.fetchone()
        if current_row is None:
            raise ValueError("Игрок больше не найден в базе.")

        old_kills = int(player["kills"] or 0)
        old_deaths = int(player["deaths"] or 0)
        old_assists = int(player["assists"] or 0)
        old_applied = player.get("applied_elo_change")
        if old_applied is None:
            old_applied = history["elo_change"]

        premium_known = bool(player.get("premium_snapshot_known"))
        premium_flag = bool(player.get("premium_at_result"))
        won = bool(history["won"])
        rw, rl = int(history["rounds_won"]), int(history["rounds_lost"])
        without_premium = calc_elo_change(won, kills, deaths, rw, rl, False)
        with_premium = calc_elo_change(won, kills, deaths, rw, rl, True)
        if not premium_known and without_premium != with_premium:
            raise ValueError("Нельзя определить Premium на момент старого матча. Изменение статистики заблокировано, чтобы не исказить ELO.")
        raw_change = with_premium if premium_flag else without_premium

        elo_before = player.get("elo_before")
        if elo_before is None:
            cur = await db.execute(
                "SELECT COALESCE(SUM(elo_change), 0) FROM matches WHERE user_id = ? AND id >= ?",
                (user_id, history["id"]),
            )
            elo_before = int(current_row[0]) - int((await cur.fetchone())[0] or 0)
        elo_before = int(elo_before)
        new_applied = apply_elo(elo_before, raw_change) - elo_before
        elo_delta = new_applied - int(old_applied)

        cur = await db.execute(
            "UPDATE players SET elo = MAX(?, elo + ?), "
            "kills = MAX(0, kills + ?), deaths = MAX(0, deaths + ?), assists = MAX(0, assists + ?) "
            "WHERE user_id = ?",
            (MIN_ELO, elo_delta, kills - old_kills, deaths - old_deaths,
             assists - old_assists, user_id),
        )
        if cur.rowcount != 1:
            await db.rollback()
            return None
        await db.execute(
            "UPDATE matches SET kills = ?, deaths = ?, assists = ?, elo_change = ? WHERE id = ?",
            (kills, deaths, assists, new_applied, history["id"]),
        )
        await db.execute(
            "UPDATE finished_match_players SET kills = ?, deaths = ?, assists = ?, "
            "applied_elo_change = ?, elo_before = ? WHERE fm_id = ? AND user_id = ?",
            (kills, deaths, assists, new_applied, elo_before, fm_id, user_id),
        )
        old_mvp_id = int(fm["mvp_user_id"]) if fm.get("mvp_user_id") is not None else None
        new_mvp_id, new_mvp_score = await _refresh_mvp_db(db, fm_id)
        await _log_match_event(
            db, fm_id, "player_stats_changed", by,
            old_value=f"{old_kills}/{old_deaths}/{old_assists}",
            new_value=f"{kills}/{deaths}/{assists}", player_id=user_id,
        )
        rebuilt_elo = await _rebuild_player_elo_from_anchor(
            db, int(user_id), int(history["id"]), elo_before, include_anchor=True
        )
        await db.commit()

    elo_delta = rebuilt_elo - int(current_row[0])
    return {
        "user_id": user_id,
        "old": (old_kills, old_deaths, old_assists),
        "new": (kills, deaths, assists),
        "elo_delta": elo_delta,
        "elo": int(rebuilt_elo),
        "old_mvp_id": old_mvp_id,
        "mvp_user_id": new_mvp_id,
        "mvp_score": new_mvp_score,
    }


async def set_field(fm_id: int, sql: str, args: tuple) -> bool:
    """Меняет данные матча, пока он ждёт проверки."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(sql, args)
        await db.commit()
        return cur.rowcount == 1


# ---------------------------------------------------------------- карточка матча (скриншот + кнопки)

def _nick(p: dict) -> str:
    return html.escape(p["nickname"])


def ct_t_score(fm: dict):
    """Счёт матча в порядке (КТ, Т) или None."""
    if fm["score1"] is None:
        return None
    return (fm["score1"], fm["score2"]) if team_side(fm, 1) == "CT" else (fm["score2"], fm["score1"])


def team_of_side(fm: dict, side: str) -> int:
    # Если итоговый счёт уже известен, возвращаем команду на фактической
    # стороне после обязательной смены сторон в новой приватке.
    return 1 if team_side(fm, 1) == side else 2


def _stat(p: dict) -> str:
    return f"{p['kills']}/{p['deaths']}/{p['assists'] or 0}" if p["kills"] is not None else "—"


def card_text(fm: dict, pls: list) -> str:
    host = next((p for p in pls if p["user_id"] == fm["host_id"]), None)
    lines = [
        f"🏁 <b>Матч #{fm['id']}</b> · {fm['mode']}v{fm['mode']} · {map_label(fm['map'])}",
        f"🕒 {datetime.fromtimestamp(fm['created_at']).strftime('%d.%m.%Y %H:%M')} · хост: "
        f"{_nick(host) if host else fm['host_id']}",
        f"Статус: {STATUS.get(fm['status'], fm['status'])}", "",
    ]
    for side in ("CT", "T"):
        lines.append(f"<b>Команда {mapveto.side_label(side)}</b>")
        for p in (p for p in pls if p["team"] == team_of_side(fm, side)):
            lines.append(f"• {_nick(p)} · K/D/A <b>{_stat(p)}</b>")
        lines.append("")
    if fm["winner"] in (1, 2):
        lines.append(f"🏆 Победа: <b>{mapveto.side_label(team_side(fm, fm['winner']))}</b>")
    else:
        lines.append("🏆 Победа: не выбрана")
    sc = ct_t_score(fm)
    lines.append(f"📊 Счёт (КТ : Т): <b>{f'{sc[0]}:{sc[1]}' if sc else 'не введён'}</b>")
    return "\n".join(lines)


def card_kb(fm: dict, pls: list) -> InlineKeyboardMarkup:
    back = [InlineKeyboardButton(text="⬅️ К списку", callback_data="adm:done:0")]
    if fm["status"] == "done":
        ordered = [p for side in ("CT", "T") for p in pls if p["team"] == team_of_side(fm, side)]
        player_rows = [[InlineKeyboardButton(
            text=f"📊 {p['nickname'][:14]} · {_stat(p)}",
            callback_data=f"fm:doneplayer:{fm['id']}:{p['user_id']}",
        )] for p in ordered]
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✏️ Изменить счёт матча", callback_data=f"fm:doneedit:{fm['id']}")],
            *player_rows,
            [InlineKeyboardButton(text="🚫 Отменить матч и откатить статистику", callback_data=f"fm:cancel:{fm['id']}")],
            back,
        ])
    if fm["status"] != "pending":
        return InlineKeyboardMarkup(inline_keyboard=[back])
    fid = fm["id"]
    ordered = [p for side in ("CT", "T") for p in pls if p["team"] == team_of_side(fm, side)]
    btns = [InlineKeyboardButton(
        text=("✏️ " if p["kills"] is None else "✔️ ") + p["nickname"][:12] + ("" if p["kills"] is None else f" {_stat(p)}"),
        callback_data=f"fm:p:{fid}:{p['user_id']}") for p in ordered]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([InlineKeyboardButton(
        text=("✅ " if fm["winner"] == team_of_side(fm, side) else "🏆 ") + mapveto.side_label(side),
        callback_data=f"fm:w:{fid}:{team_of_side(fm, side)}") for side in ("CT", "T")])
    rows.append([InlineKeyboardButton(text="📊 Счёт матча", callback_data=f"fm:s:{fid}")])
    rows.append([InlineKeyboardButton(text="✅ Занести результаты", callback_data=f"fm:ok:{fid}")])
    rows.append([InlineKeyboardButton(text="🗑 Отклонить", callback_data=f"fm:rej:{fid}"), *back])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _edit(bot, chat_id: int, msg_id: int, text: str, kb) -> None:
    """Правит подпись карточки (скриншота); если это обычное текстовое сообщение — его текст."""
    try:
        await bot.edit_message_caption(chat_id=chat_id, message_id=msg_id, caption=text, reply_markup=kb)
    except TelegramBadRequest as e:
        if "not modified" in str(e):
            return
        with contextlib.suppress(TelegramBadRequest):
            await bot.edit_message_text(text, chat_id=chat_id, message_id=msg_id, reply_markup=kb)


async def _refresh(bot, chat_id: int, msg_id: int, fm_id: int) -> None:
    fm, pls = await load(fm_id)
    if fm is not None:
        await _edit(bot, chat_id, msg_id, card_text(fm, pls), card_kb(fm, pls))


async def _send_card(bot, chat_id: int, fm: dict, pls: list) -> None:
    text, kb = card_text(fm, pls), card_kb(fm, pls)
    try:
        await bot.send_photo(chat_id, fm["photo_id"], caption=text, reply_markup=kb)
    except TelegramBadRequest:
        await bot.send_message(chat_id, text + "\n\n⚠️ Скриншот недоступен.", reply_markup=kb)


# ---------------------------------------------------------------- список завершённых матчей

async def list_page(page: int):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*), COALESCE(SUM(status = 'pending'), 0) FROM finished_matches")
        total, pending = await cur.fetchone()
        pages = max(1, -(-total // PER_PAGE))
        page = min(max(page, 0), pages - 1)
        cur = await db.execute(
            "SELECT id, mode, map, status, created_at FROM finished_matches "
            "ORDER BY (status = 'pending') DESC, id DESC LIMIT ? OFFSET ?", (PER_PAGE, page * PER_PAGE))
        rows = await cur.fetchall()
    text = f"📋 <b>Завершённые матчи</b> · {total}\nЖдут проверки: {pending}"
    if not total:
        text += "\n\nПока никто не прислал итоги."
    kb_rows = [[InlineKeyboardButton(
        text=f"{STATUS_ICON.get(st, '•')} #{i} · {mode}v{mode} · {map_name(mp)} · "
             f"{datetime.fromtimestamp(ts).strftime('%d.%m %H:%M')}",
        callback_data=f"fm:open:{i}")] for i, mode, mp, st, ts in rows]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"adm:done:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"adm:done:{page}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"adm:done:{page + 1}"))
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton(text="⬅️ К разделу Матчи", callback_data="adm:section:matches")])
    return text, InlineKeyboardMarkup(inline_keyboard=kb_rows)


@admin_router.callback_query(F.data.regexp(r"^adm:done:\d+$"))
async def show_list(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await list_page(int(call.data.split(":")[2]))
    if call.message.text is not None:
        await admin.edit(call.bot, call.message.chat.id, call.message.message_id, text, kb)
    else:       # нажали под скриншотом — его в текст не превратить, шлём новое сообщение (старое уберёт автоочистка)
        await call.message.answer(text, reply_markup=kb)
    await call.answer()


@admin_router.callback_query(F.data.regexp(r"^fm:open:\d+$"))
async def open_card(call: CallbackQuery, state: FSMContext):
    await state.clear()
    fm, pls = await load(int(call.data.split(":")[2]))
    if fm is None:
        await call.answer("Матч не найден.", show_alert=True)
        return
    if call.message.photo:      # уже карточка со скриншотом — обновляем на месте
        await _edit(call.bot, call.message.chat.id, call.message.message_id, card_text(fm, pls), card_kb(fm, pls))
    else:
        await _send_card(call.bot, call.message.chat.id, fm, pls)
    await call.answer()


async def _pending(call: CallbackQuery, fm_id: int):
    """Матч, который ещё можно править, иначе None (админу показывается предупреждение)."""
    fm, pls = await load(fm_id)
    if fm is None or fm["status"] != "pending":
        await call.answer("Этот матч уже обработан.", show_alert=True)
        return None, []
    return fm, pls


def _cancel_kb(fm_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Отмена", callback_data=f"fm:open:{fm_id}")]])


# ---------------------------------------------------------------- ввод счёта игрока

@admin_router.callback_query(F.data.regexp(r"^fm:p:\d+:\d+$"))
async def pick_player(call: CallbackQuery, state: FSMContext):
    _, _, fm_id, uid = call.data.split(":")
    fm, pls = await _pending(call, int(fm_id))
    p = next((p for p in pls if p["user_id"] == int(uid)), None)
    if fm is None or p is None:
        return
    await state.clear()
    await state.set_state(ResultFlow.stats)
    await state.update_data(fm=fm["id"], uid=p["user_id"], chat=call.message.chat.id, msg=call.message.message_id)
    await _edit(call.bot, call.message.chat.id, call.message.message_id,
                f"✏️ <b>{_nick(p)}</b> · команда {mapveto.side_label(team_side(fm, p['team']))}\n\n"
                "Введи <b>убийства, смерти и ассисты</b> со скриншота через пробел, например: <code>15 7 3</code>",
                _cancel_kb(fm["id"]))
    await call.answer()


@admin_router.message(ResultFlow.stats, F.text, ~F.text.startswith("/"))
async def got_stats(message: Message, state: FSMContext):
    kda = parse_triple(message.text, MAX_KD)
    if kda is None:
        await cleanup.temp_reply(message, "❌ Нужны три числа: убийства, смерти, ассисты — например 15 7 3")
        return
    data = await state.get_data()
    await state.clear()
    await set_field(data["fm"], "UPDATE finished_match_players SET kills = ?, deaths = ?, assists = ? WHERE fm_id = ? AND user_id = ? "
                    "AND EXISTS (SELECT 1 FROM finished_matches WHERE id = ? AND status = 'pending')",
                    (kda[0], kda[1], kda[2], data["fm"], data["uid"], data["fm"]))
    await _refresh(message.bot, data["chat"], data["msg"], data["fm"])


# ---------------------------------------------------------------- победитель и счёт матча

@admin_router.callback_query(F.data.regexp(r"^fm:w:\d+:[12]$"))
async def set_winner(call: CallbackQuery, state: FSMContext):
    _, _, fm_id, team = call.data.split(":")
    fm, pls = await _pending(call, int(fm_id))
    if fm is None:
        return
    team = int(team)
    if fm["score1"] is None or fm["score2"] is None:
        await call.answer("Сначала введи итоговый счёт КТ:Т — бот сам учтёт смену сторон и определит победителя.", show_alert=True)
        return
    if (1 if fm["score1"] > fm["score2"] else 2) != team:
        await call.answer("Это противоречит введённому счёту. Сначала поправь счёт.", show_alert=True)
        return
    await state.clear()
    await set_field(fm["id"], "UPDATE finished_matches SET winner = ? WHERE id = ? AND status = 'pending'", (team, fm["id"]))
    await _refresh(call.bot, call.message.chat.id, call.message.message_id, fm["id"])
    await call.answer()


@admin_router.callback_query(F.data.regexp(r"^fm:s:\d+$"))
async def ask_score(call: CallbackQuery, state: FSMContext):
    fm, pls = await _pending(call, int(call.data.split(":")[2]))
    if fm is None:
        return
    await state.clear()
    await state.set_state(ResultFlow.score)
    await state.update_data(fm=fm["id"], chat=call.message.chat.id, msg=call.message.message_id)
    mode = int(fm["mode"])
    if mode in (2, 4, 5):
        switch_after = _side_switch_after(mode)
        target = 8 if mode == 2 else 10
        start_side = str(fm["side1"])
        prompt = (
            f"📊 Введи итоговый счёт <b>КТ : Т</b> со скриншота, например <code>{target}:7</code>.\n"
            f"Команда 1 начала за <b>{mapveto.side_label(start_side)}</b>; после <b>{switch_after}</b> сыгранных раундов стороны меняются. "
            f"Бот сам определит сторону каждой команды после смены и победителя. Для {mode}v{mode} победитель должен набрать ровно <b>{target}</b> раундов."
        )
    else:
        prompt = "📊 Введи счёт матча в формате <i>КТ : Т</i>, например: <code>13:7</code>."
    await _edit(call.bot, call.message.chat.id, call.message.message_id, prompt, _cancel_kb(fm["id"]))
    await call.answer()


@admin_router.message(ResultFlow.score, F.text, ~F.text.startswith("/"))
async def got_score(message: Message, state: FSMContext):
    pair = parse_pair(message.text, MAX_ROUNDS)
    if pair is None or pair[0] == pair[1]:
        await cleanup.temp_reply(message, "❌ Формат: 13:7 (ничья не поддерживается)")
        return
    data = await state.get_data()
    fm, _ = await load(data["fm"])
    if fm is None or fm["status"] != "pending":
        await state.clear()
        return
    ct_score, t_score = pair
    try:
        if int(fm["mode"]) in (2, 4, 5):
            s1, s2, _swapped, _end_side = side_score_to_team_score(
                int(fm["mode"]), str(fm["side1"]), ct_score, t_score,
                require_finished_score=True,
            )
        else:
            # Совместимость с архивными режимами без автоматической смены сторон.
            s1, s2 = ((ct_score, t_score) if fm["side1"] == "CT" else (t_score, ct_score))
    except ValueError as exc:
        await cleanup.temp_reply(message, f"❌ {html.escape(str(exc))}")
        return
    leader = 1 if s1 > s2 else 2
    if fm["winner"] in (1, 2) and fm["winner"] != leader:
        await cleanup.temp_reply(message, f"❌ Счёт не совпадает с победителем: по нему выигрывает {mapveto.side_label(team_side(fm, leader))}")
        return
    await state.clear()
    await set_field(fm["id"], "UPDATE finished_matches SET score1 = ?, score2 = ?, winner = ? WHERE id = ? AND status = 'pending'",
                    (s1, s2, leader, fm["id"]))
    await _refresh(message.bot, data["chat"], data["msg"], fm["id"])


@admin_router.callback_query(F.data.regexp(r"^fm:doneplayer:\d+:\d+$"))
async def pick_done_player(call: CallbackQuery, state: FSMContext):
    _, _, fm_id, uid = call.data.split(":")
    fm, pls = await load(int(fm_id))
    player = next((p for p in pls if int(p["user_id"]) == int(uid)), None)
    if fm is None or fm["status"] != "done" or player is None:
        await call.answer("Игрок или завершённый матч не найден.", show_alert=True)
        return
    await state.clear()
    await state.set_state(ResultFlow.done_stats)
    await state.update_data(fm=int(fm_id), uid=int(uid), chat=call.message.chat.id, msg=call.message.message_id)
    await _edit(
        call.bot, call.message.chat.id, call.message.message_id,
        f"📊 <b>Изменить статистику игрока</b>\n{_nick(player)} · <code>{uid}</code>\n"
        f"Сейчас K/D/A: <b>{_stat(player)}</b>\n\n"
        "Введи новые убийства, смерти и ассисты через пробел, например: <code>18 9 4</code>. "
        "ELO и общая статистика профиля пересчитаются.",
        _cancel_kb(int(fm_id)),
    )
    await call.answer()


@admin_router.message(ResultFlow.done_stats, F.text, ~F.text.startswith("/"))
async def got_done_stats(message: Message, state: FSMContext):
    kda = parse_triple(message.text, MAX_KD)
    if kda is None:
        await cleanup.temp_reply(message, f"❌ Введи три числа от 0 до {MAX_KD}: убийства, смерти, ассисты. Например 18 9 4.")
        return
    data = await state.get_data()
    try:
        changed = await update_finished_player_stats(data["fm"], data["uid"], *kda, message.from_user.id)
    except ValueError as exc:
        await cleanup.temp_reply(message, "❌ " + str(exc))
        return
    await state.clear()
    await drop(message)
    if changed is None:
        await _refresh(message.bot, data["chat"], data["msg"], data["fm"])
        return
    await features.recompute_for_match(data["fm"], bot=message.bot)
    await admin.tell(
        message.bot, data["uid"],
        lambda L: t(L, "fm_player_stats_changed", id=data["fm"],
                    old="/".join(map(str, changed["old"])),
                    new="/".join(map(str, changed["new"])), elo=changed["elo"]),
    )
    if changed.get("old_mvp_id") != changed.get("mvp_user_id"):
        await mvp_announcement(message.bot, data["fm"])
    await _refresh(message.bot, data["chat"], data["msg"], data["fm"])


@admin_router.callback_query(F.data.regexp(r"^fm:doneedit:\d+$"))
async def edit_done_score_ask(call: CallbackQuery, state: FSMContext):
    fm_id = int(call.data.split(":")[2])
    fm, _ = await load(fm_id)
    if fm is None or fm["status"] != "done":
        await call.answer("Этот матч уже нельзя изменить.", show_alert=True)
        return
    await state.clear()
    await state.set_state(ResultFlow.done_score)
    await state.update_data(fm=fm_id, chat=call.message.chat.id, msg=call.message.message_id)
    score = ct_t_score(fm)
    current = f"Текущий счёт: <b>{score[0]}:{score[1]}</b> (КТ : Т)\n\n" if score else ""
    await _edit(call.bot, call.message.chat.id, call.message.message_id,
                "✏️ <b>Изменить счёт засчитанного матча</b>\n\n" + current +
                "Введи новый счёт в формате <code>13:7</code> (КТ : Т). ELO и победы будут скорректированы.",
                _cancel_kb(fm_id))
    await call.answer()


@admin_router.message(ResultFlow.done_score, F.text, ~F.text.startswith("/"))
async def got_done_score(message: Message, state: FSMContext):
    pair = parse_pair(message.text, MAX_ROUNDS)
    if pair is None or pair[0] == pair[1]:
        await cleanup.temp_reply(message, "❌ Формат: 13:7 (разные числа от 0 до 30).")
        return
    data = await state.get_data()
    try:
        changed = await update_finished_score(data["fm"], pair[0], pair[1], message.from_user.id)
    except ValueError as exc:
        await cleanup.temp_reply(message, "❌ " + str(exc))
        return
    await state.clear()
    await drop(message)
    if changed is None:
        await _refresh(message.bot, data["chat"], data["msg"], data["fm"])
        return
    fm, pls = await load(data["fm"])
    await features.recompute_for_match(data["fm"], bot=message.bot)
    for p in pls:
        lang = await i18n.get_lang(p["user_id"])
        score_text = f"{ct_t_score(fm)[0]}:{ct_t_score(fm)[1]}"
        text = (f"✏️ <b>Счёт матча #{fm['id']} изменён: {score_text}</b>\n"
                f"Результат: {'победа' if p['team'] == fm['winner'] else 'поражение'}" if lang == "ru" else
                f"✏️ <b>Match #{fm['id']} score changed: {score_text}</b>\n"
                f"Result: {'win' if p['team'] == fm['winner'] else 'loss'}")
        await features.notify(message.bot, p["user_id"], "match_results", text)
    await _refresh(message.bot, data["chat"], data["msg"], data["fm"])


@admin_router.callback_query(F.data.regexp(r"^fm:cancel:\d+$"))
async def cancel_done_ask(call: CallbackQuery):
    fm_id = int(call.data.split(":")[2])
    fm, _ = await load(fm_id)
    if fm is None or fm["status"] != "done":
        await call.answer("Этот матч уже нельзя отменить.", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Да, отменить и откатить статистику", callback_data=f"fm:cancelok:{fm_id}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"fm:open:{fm_id}")],
    ])
    await _edit(call.bot, call.message.chat.id, call.message.message_id,
                f"❓ <b>Отменить засчитанный матч #{fm_id}?</b>\n\nУ всех участников будут удалены статистика этого матча и запись из истории, ELO и число побед будут откорректированы.", kb)
    await call.answer()


@admin_router.callback_query(F.data.regexp(r"^fm:cancelok:\d+$"))
async def cancel_done_do(call: CallbackQuery):
    fm_id = int(call.data.split(":")[2])
    try:
        changed = await cancel_finished_match(fm_id, call.from_user.id)
    except ValueError as exc:
        await call.answer("❌ " + str(exc), show_alert=True)
        return
    if changed is None:
        await call.answer("Этот матч уже обработан.", show_alert=True)
        await _refresh(call.bot, call.message.chat.id, call.message.message_id, fm_id)
        return
    await features.recompute_for_match(fm_id, bot=call.bot)
    for uid in changed:
        lang = await i18n.get_lang(uid)
        text = (f"🚫 Матч #{fm_id} отменён администратором. Статистика и ELO откатаны." if lang == "ru"
                else f"🚫 Match #{fm_id} was cancelled by an administrator. Statistics and ELO were reverted.")
        await features.notify(call.bot, uid, "match_results", text)
    await _refresh(call.bot, call.message.chat.id, call.message.message_id, fm_id)
    await call.answer("Матч отменён, статистика откатана.")


@admin_router.message(StateFilter(ResultFlow), ~F.text)
async def wrong_input(message: Message):
    await cleanup.temp_reply(message, "❌ Отправь текстовое сообщение.")


# ---------------------------------------------------------------- подтверждение и зачёт

@admin_router.callback_query(F.data.regexp(r"^fm:ok:\d+$"))
async def confirm(call: CallbackQuery, state: FSMContext):
    fm, pls = await _pending(call, int(call.data.split(":")[2]))
    if fm is None:
        return
    lack = missing(fm, pls)
    if lack:
        await call.answer("Не заполнено: " + ", ".join(lack), show_alert=True)
        return
    await state.clear()
    plan = await preview(fm, pls)
    lines = [f"❓ <b>Занести результаты матча #{fm['id']}?</b>", ""]
    lines += [f"{'🟢' if r['won'] else '🔴'} {html.escape(r['nickname'])} · {r['kills']}/{r['deaths']}/{r['assists']} · "
              f"{r['old']} → <b>{r['new']}</b> ({r['change']:+d})" for r in plan]
    lines += ["", "Игрокам обновятся ELO, матчи, победы, убийства, смерти и ассисты, а матч попадёт в историю."]
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Занести", callback_data=f"fm:go:{fm['id']}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"fm:open:{fm['id']}")],
    ])
    await _edit(call.bot, call.message.chat.id, call.message.message_id, "\n".join(lines), kb)
    await call.answer()


@admin_router.callback_query(F.data.regexp(r"^fm:go:\d+$"))
async def apply(call: CallbackQuery):
    fm_id = int(call.data.split(":")[2])
    results = await finalize(fm_id, call.from_user.id)
    if results is None:
        await call.answer("Матч уже обработан или данные не заполнены.", show_alert=True)
        await _refresh(call.bot, call.message.chat.id, call.message.message_id, fm_id)
        return
    fm, _ = await load(fm_id)
    await features.recompute_for_match(fm_id, bot=call.bot)
    for r in results:
        lang = await i18n.get_lang(r["user_id"])
        result_label = ("Победа" if r["won"] else "Поражение") if lang == "ru" else ("Win" if r["won"] else "Loss")
        text = (f"🏁 <b>Матч #{fm_id} завершён: {result_label}</b>\n"
                f"Карта: {html.escape(map_name(fm['map']))} · счёт: {r['rw']}:{r['rl']}\n"
                f"K/D/A: {r['kills']}/{r['deaths']}/{r['assists']}\n"
                f"ELO: {r['old']} → <b>{r['new']}</b> ({r['change']:+d})")
        if lang == "en":
            text = (f"🏁 <b>Match #{fm_id} finished: {result_label}</b>\n"
                    f"Map: {html.escape(map_name(fm['map']))} · score: {r['rw']}:{r['rl']}\n"
                    f"K/D/A: {r['kills']}/{r['deaths']}/{r['assists']}\n"
                    f"ELO: {r['old']} → <b>{r['new']}</b> ({r['change']:+d})")
        await features.notify(call.bot, r["user_id"], "match_results", text)
    await mvp_announcement(call.bot, fm_id)
    await _refresh(call.bot, call.message.chat.id, call.message.message_id, fm_id)
    await call.answer(f"✅ Занесено игроков: {len(results)}")


EVENTS_PER_PAGE = 8


def _event_line(row) -> str:
    event_id, fm_id, event_type, actor_id, player_id, old_value, new_value, created_at = row
    stamp = datetime.fromtimestamp(created_at).strftime("%d.%m.%Y %H:%M")
    if event_type == "match_cancelled":
        return f"🗑 <b>Матч #{fm_id} успешно удалён</b> · админ <code>{actor_id}</code> · {stamp}"
    if event_type == "active_match_cancelled":
        return f"🗑 <b>Текущий матч #{html.escape(old_value)} успешно удалён</b> · админ <code>{actor_id}</code> · {stamp}"
    if event_type == "score_changed":
        return (f"✏️ <b>Счёт матча #{fm_id} изменён</b>: <code>{html.escape(old_value)}</code> → "
                f"<b><code>{html.escape(new_value)}</code></b> · админ <code>{actor_id}</code> · {stamp}")
    if event_type == "player_stats_changed":
        return (f"📊 <b>Статистика игрока</b> <code>{player_id}</code> в матче #{fm_id}: "
                f"<code>{html.escape(old_value)}</code> → <b><code>{html.escape(new_value)}</code></b> · "
                f"админ <code>{actor_id}</code> · {stamp}")
    return f"• Матч #{fm_id} · {html.escape(event_type)} · {stamp}"


async def history_page(page: int):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT COUNT(*) FROM finished_match_events")
        total = int((await cur.fetchone())[0])
        pages = max(1, -(-total // EVENTS_PER_PAGE))
        page = min(max(page, 0), pages - 1)
        cur = await db.execute(
            "SELECT id, fm_id, event_type, actor_id, player_id, old_value, new_value, created_at "
            "FROM finished_match_events ORDER BY id DESC LIMIT ? OFFSET ?",
            (EVENTS_PER_PAGE, page * EVENTS_PER_PAGE),
        )
        rows = await cur.fetchall()
    lines = [f"📜 <b>История изменений</b> · {total}",
             "Удаление матчей, изменение счёта и статистики игроков.", ""]
    if rows:
        lines.extend(_event_line(row) for row in rows)
    else:
        lines.append("Пока изменений нет.")
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️", callback_data=f"adm:history:{page - 1}"))
    if pages > 1:
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"adm:history:{page}"))
    if page < pages - 1:
        nav.append(InlineKeyboardButton(text="▶️", callback_data=f"adm:history:{page + 1}"))
    kb_rows = [nav] if nav else []
    for row in rows:
        if row[2] != "active_match_cancelled" and int(row[1]) > 0:
            kb_rows.append([InlineKeyboardButton(text=f"Открыть матч #{row[1]}", callback_data=f"fm:open:{row[1]}")])
    kb_rows.append([InlineKeyboardButton(text="⬅️ В админ-панель", callback_data="adm:home")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=kb_rows)


@admin_router.callback_query(F.data.regexp(r"^adm:history:\d+$"))
async def show_history(call: CallbackQuery, state: FSMContext):
    await state.clear()
    text, kb = await history_page(int(call.data.split(":")[2]))
    await admin.edit(call.bot, call.message.chat.id, call.message.message_id, text, kb)
    await call.answer()


@admin_router.callback_query(F.data.regexp(r"^fm:rej:\d+$"))
async def reject_ask(call: CallbackQuery, state: FSMContext):
    fm, _ = await _pending(call, int(call.data.split(":")[2]))
    if fm is None:
        return
    await state.clear()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🗑 Да, отклонить", callback_data=f"fm:rejok:{fm['id']}")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=f"fm:open:{fm['id']}")],
    ])
    await _edit(call.bot, call.message.chat.id, call.message.message_id,
                f"❓ Отклонить итоги матча <b>#{fm['id']}</b>?\nСтатистика игрокам не засчитается, игроки получат уведомление.", kb)
    await call.answer()


@admin_router.callback_query(F.data.regexp(r"^fm:rejok:\d+$"))
async def reject_do(call: CallbackQuery):
    fm_id = int(call.data.split(":")[2])
    ok = await set_field(fm_id, "UPDATE finished_matches SET status = 'rejected', done_at = ?, done_by = ? "
                         "WHERE id = ? AND status = 'pending'", (int(time.time()), call.from_user.id, fm_id))
    if not ok:
        await call.answer("Этот матч уже обработан.", show_alert=True)
    else:
        _, pls = await load(fm_id)
        for p in pls:
            await admin.tell(call.bot, p["user_id"], lambda L, i=fm_id: t(L, "fm_rejected", id=i))
        await call.answer("🗑 Отклонено")
    await _refresh(call.bot, call.message.chat.id, call.message.message_id, fm_id)


# ---------------------------------------------------------------- тексты

i18n._T.update({
    "match_screenshot_shared": (
        "📸 <b>Скриншот матча #{id}</b>\nХост <b>{nick}</b> отправил итоговый экран. Скриншот получен от хоста; результаты ожидают проверки администратором.",
        "📸 <b>Match #{id} screenshot</b>\nHost <b>{nick}</b> sent the final screen. The screenshot is from the host; results are awaiting administrator review."),
    "match_result_sent": (
        "🏁 Матч завершён: хост отправил итоги. Статистика появится в профиле после проверки администратором. "
        "Можешь вернуться в меню.",
        "🏁 The match is over: the host sent the results. Your stats will appear in your profile after an administrator "
        "checks them. You can go back to the menu."),
    "fm_new_admin": (
        "🏁 Новые итоги матча #{id} ({mode}) ждут проверки: /admin → «Завершённые матчи».",
        "🏁 Match #{id} ({mode}) results are waiting for review: /admin → “Finished matches”."),
    "fm_notice": (
        "🏁 <b>Результаты матча занесены</b>\n{res} · {map} · <code>{rw}:{rl}</code>\nK/D/A: {k}/{d}/{a}\n"
        "ELO: {old} → <b>{new}</b> ({chg:+d})",
        "🏁 <b>Match results recorded</b>\n{res} · {map} · <code>{rw}:{rl}</code>\nK/D/A: {k}/{d}/{a}\n"
        "ELO: {old} → <b>{new}</b> ({chg:+d})"),
    "fm_rejected": (
        "🗑 Итоги матча #{id} отклонены администратором — статистика не засчитана.",
        "🗑 The results of match #{id} were rejected by an administrator — no stats were recorded."),
    "fm_cancelled": (
        "🚫 Матч #{id} отменён администратором. Статистика и ELO этого матча отменены.",
        "🚫 Match #{id} was cancelled by an administrator. Its stats and ELO change were reverted."),
    "fm_score_changed": (
        "✏️ Администратор изменил счёт матча #{id}: {score}. Твой результат: {result}.",
        "✏️ An administrator changed match #{id} score to {score}. Your result: {result}."),
    "fm_player_stats_changed": (
        "📊 Администратор изменил твою статистику в матче #{id}: {old} → {new}. Текущий ELO: {elo}.",
        "📊 An administrator changed your stats in match #{id}: {old} → {new}. Current ELO: {elo}."),
})