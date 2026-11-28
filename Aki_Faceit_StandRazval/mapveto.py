"""Бан карт после того, как матч найден.

Как это работает
  • В каждой команде выбирается капитан. Среди игроков с активным Premium приоритет у тех, у кого в настройках
    включён «Приоритет капитана» (по умолчанию включён); если таких нет — капитан случайный.
  • В пуле пять карт. Капитаны по очереди банят карты, пока не останется одна — она и играется (всего четыре бана).
  • На каждый бан 20 секунд (BAN_SECONDS). Не успел — карта банится случайно.
  • Экран боя — то самое сообщение «матч найден» у каждого игрока: капитану показываются кнопки бана, остальным — ожидание.
    Таймер на экране обновляется каждые TICK_SECONDS секунд.

Подключение (см. bot.py):
    await mapveto.init_db()
    dp.include_router(mapveto.router)
    await mapveto.start(bot, match_id, "2v2", team_a, team_b)      # когда матч собран
    await mapveto.discard(match_id)                                # когда матч завершён
    await mapveto.drop_player(user_id)                              # игрока убрали из матча (бан)
После бана карт игроки получают режим и карту. Для 2v2 выбирается «Союзники», для 4v4 и 5v5 —
  «Соревновательный». Хост (pick_host) получает в личное сообщение список ID всех игроков и должен
  пригласить каждого по ID. Остальные добавляют хоста в друзья и отправляют ему «.» в игровое ЛС.
Режим 1v1 — «аимка» (разминка): бана карт нет, играется только Training Outside (командный бой) в закрытом лобби.
  Игроки видят только, кто хост. Хост присылает скриншот итога — его получает соперник, и дуэль завершается.
  Ничего не сохраняется: ни в «Завершённые матчи», ни в статистику, K/D и ELO не меняются.
Callback-кнопки начинаются с "veto:" — bot.MatchLockMiddleware пропускает их, пока игрок заблокирован в матче.
"""
import asyncio
import html
import logging
import math
import random
import time
import json
import os
from dataclasses import dataclass, field

import aiosqlite
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, FSInputFile

import i18n
from elo import get_level
from i18n import t
from shop import DB_PATH, is_premium

BAN_SECONDS = 20       # время на один бан
TICK_SECONDS = 5       # как часто обновляется таймер на экранах
NON_PREMIUM_CAPTAIN_CHANCE = 0.25   # шанс, что капитаном станет игрок без Premium (если в команде есть Premium с приоритетом)
# ключ -> (эмодзи, название); ключи — в callback_data
MAPS = {
    "sandstone": ("☀️", "Sandstone"),
    "rust": ("🏭", "Rust"),
    "province": ("🐎", "Province"),
    "zone9": ("🌌", "Zone 9"),
    "sakura": ("🌸", "Sakura"),
}
# Совместимость с незавершёнными матчами и старыми записями из версии,
# где новая карта временно называлась Zona 0.
MAP_ALIASES = {
    # Старые варианты названия встречаются в сохранённых матчах и статистике.
    "zona0": "zone9", "zona 0": "zone9",
    "zona9": "zone9", "zona 9": "zone9",
}


def canonical_map_key(key: str | None) -> str | None:
    if key is None:
        return None
    raw = str(key).strip().lower()
    compact = raw.replace(" ", "")
    return MAP_ALIASES.get(raw, MAP_ALIASES.get(compact, compact))

# стороны в режиме «Закладка бомбы»: код -> (RU, EN)
SIDES = {"CT": ("🔵 КТ", "🔵 CT"), "T": ("🟠 Т", "🟠 T")}


def side_label(side: str, lang: str = "ru") -> str:
    return SIDES[side][1 if lang == "en" else 0]


def other_side(side: str) -> str:
    return "T" if side == "CT" else "CT"


# Сколько игроков должны нажать «Отменить матч»: размер команды -> число голосов.
# Старые матчи 3v3 могут ещё жить после обновления, поэтому legacy-значение 3 оставлено.
CANCEL_VOTES = {1: 2, 2: 3, 3: 4, 4: 6, 5: 8}

router = Router()
on_cancel = None      # bot.py подставляет: async (bot, match_id, text_key) — отменить матч и разблокировать игроков
on_message_replaced = None  # bot.py подставляет: sync (user_id, new_message_id) — синхронизировать MatchLock
on_map_ready = None           # оставлено для совместимости старых модулей; подтверждение «Я в лобби» отключено


DUEL_MAP = "training_outside"       # единственная карта режима 1v1 (в MAPS её нет — в бане карт не участвует)
DUEL_MAP_TITLE = ("🎯", "Training Outside")


def map_label(key: str) -> str:
    key = canonical_map_key(key)
    emoji, title = DUEL_MAP_TITLE if key == DUEL_MAP else MAPS[key]
    return f"{emoji} {title}"


@dataclass
class Veto:
    match_id: int
    mode: str
    team_a: list
    team_b: list
    captains: tuple          # (user_id капитана команды 1, user_id капитана команды 2)
    players: list            # Searcher'ы: нужны chat_id / message_id / lang / nickname / elo
    nicks: dict
    remaining: list
    bans: list = field(default_factory=list)      # (ключ карты, кто банил, автоматически ли)
    turn: int = 0                                 # 0 — банит первый капитан, 1 — второй
    deadline: float = 0.0
    done: bool = False
    map: str | None = None                        # итоговая карта
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    created: float = field(default_factory=time.time)
    votes: set = field(default_factory=set)       # user_id игроков, нажавших «Отменить матч»
    sides: tuple = ("CT", "T")                    # стартовая сторона команды 1 и команды 2
    duel: bool = False                            # режим 1v1 (аимка): без бана карт, без статистики
    host: int | None = None                       # user_id хоста матча (создаёт лобби)
    game_ids: dict = field(default_factory=dict)  # user_id -> игровой ID
    away: set = field(default_factory=set)        # user_id игроков, которые сейчас в поддержке (их экран матча не перерисовываем)
    reserved: bool = False                       # ID и состав сохранены, но запуск Map Veto ещё не завершён
    invalid_roster: bool = False                 # состав был принудительно изменён и матч нужно отменить
    lobby_check_started: bool = False            # проверка, что все реально вошли в закрытое лобби
    lobby_deadline: float = 0.0
    lobby_ready: set = field(default_factory=set)
    tournament_match_id: int | None = None  # ID встречи в турнирной сетке
    tournament_game_no: int = 0             # номер карты в серии BO1/BO3/BO5
    host_after_veto: bool = False            # для турниров хост выбирается после бан-пика
    series_best_of: int = 1                  # BO3/BO5 турнирная карта-последовательность
    series_veto: bool = False                # специальный draft карт на всю серию, а не на одну карту
    series_maps: list = field(default_factory=list)   # выбранные карты по порядку, затем decider
    series_picks: list = field(default_factory=list)  # (map_key, captain_id, auto)

    def need_votes(self) -> int:
        """Сколько голосов нужно для отмены: по таблице CANCEL_VOTES, но не больше, чем игроков в матче."""
        return max(1, min(CANCEL_VOTES.get(len(self.team_a), len(self.players)), len(self.players)))

    def vote_count(self) -> int:
        return len(self.votes & {p.user_id for p in self.players})


vetos: dict[int, Veto] = {}          # match_id -> Veto
_tasks: set = set()                  # чтобы фоновые задачи не собирал GC
_tasks_by_match: dict[int, asyncio.Task] = {}


# ---------------------------------------------------------------- настройка «Приоритет капитана»

async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("PRAGMA table_info(players)")
        cols = {row[1] for row in await cur.fetchall()}
        if "captain_priority" not in cols:
            await db.execute("ALTER TABLE players ADD COLUMN captain_priority INTEGER NOT NULL DEFAULT 1")
        if "host_priority" not in cols:
            await db.execute("ALTER TABLE players ADD COLUMN host_priority INTEGER NOT NULL DEFAULT 1")
        # Активные матчи переживают перезапуск процесса. ID выдаётся SQLite AUTOINCREMENT,
        # поэтому после удаления завершённых записей номера не переиспользуются.
        await db.execute(
            "CREATE TABLE IF NOT EXISTS active_matches ("
            "match_id INTEGER PRIMARY KEY AUTOINCREMENT, payload TEXT NOT NULL, created_at INTEGER NOT NULL)"
        )
        await db.commit()


async def allocate_match_id(mode: str, team_a: list, team_b: list) -> int:
    """Резервирует ID и сохраняет состав до любых дальнейших await/запросов."""
    players = team_a + team_b
    payload = json.dumps({
        "reserved": True, "mode": mode,
        "team_a": [p.user_id for p in team_a],
        "team_b": [p.user_id for p in team_b],
        "players": [_player_payload(p) for p in players],
    }, ensure_ascii=False)
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO active_matches (payload, created_at) VALUES (?, ?)",
            (payload, int(time.time())),
        )
        await db.commit()
        return int(cur.lastrowid)


def _player_payload(p) -> dict:
    return {
        "user_id": int(p.user_id), "nickname": str(p.nickname), "elo": int(p.elo),
        "played": int(getattr(p, "played", 0)), "chat_id": int(p.chat_id),
        "message_id": int(p.message_id), "started": float(p.started),
        "lang": str(getattr(p, "lang", "ru")), "has_photo": bool(getattr(p, "has_photo", False)),
    }


def _veto_payload(v: "Veto") -> str:
    return json.dumps({
        "mode": v.mode,
        "team_a": [p.user_id for p in v.team_a],
        "team_b": [p.user_id for p in v.team_b],
        "players": [_player_payload(p) for p in v.players],
        "captains": list(v.captains), "nicks": v.nicks,
        "remaining": v.remaining, "bans": v.bans, "turn": v.turn,
        "deadline": v.deadline, "done": v.done, "map": v.map,
        "created": v.created, "votes": list(v.votes),
        "sides": list(v.sides), "duel": v.duel, "host": v.host,
        "game_ids": v.game_ids, "reserved": False, "invalid_roster": v.invalid_roster,
        "lobby_check_started": v.lobby_check_started, "lobby_deadline": v.lobby_deadline,
        "lobby_ready": list(v.lobby_ready),
        "tournament_match_id": v.tournament_match_id,
        "tournament_game_no": v.tournament_game_no,
        "host_after_veto": v.host_after_veto,
        "series_best_of": v.series_best_of, "series_veto": v.series_veto,
        "series_maps": v.series_maps, "series_picks": v.series_picks,
    }, ensure_ascii=False)


async def persist(v: "Veto") -> None:
    """Сохраняет актуальное состояние матча; в случае ошибки вызывающий код обработает её."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO active_matches (match_id, payload, created_at) VALUES (?, ?, ?) "
            "ON CONFLICT(match_id) DO UPDATE SET payload = excluded.payload, created_at = excluded.created_at",
            (v.match_id, _veto_payload(v), int(v.created)),
        )
        await db.commit()


async def restore_active_matches(player_factory) -> list["Veto"]:
    """Восстанавливает активные матчи из SQLite. player_factory — Searcher из bot.py."""
    restored: list[Veto] = []
    async with aiosqlite.connect(DB_PATH) as db:
        rows = await (await db.execute("SELECT match_id, payload FROM active_matches ORDER BY match_id")).fetchall()
    for match_id, raw in rows:
        try:
            data = json.loads(raw)
            player_by_id = {int(item["user_id"]): player_factory(**item) for item in data["players"]}
            players = list(player_by_id.values())
            team_a = [player_by_id[int(uid)] for uid in data["team_a"] if int(uid) in player_by_id]
            team_b = [player_by_id[int(uid)] for uid in data["team_b"] if int(uid) in player_by_id]
            if not players or len(team_a) + len(team_b) != len(players):
                raise ValueError("повреждённый или несогласованный состав матча")
            if data.get("reserved"):
                # Процесс мог завершиться после извлечения игроков из очереди, но до
                # запуска Map Veto. Возвращаем этот состав в поиск при старте.
                v = Veto(
                    match_id=int(match_id), mode=str(data["mode"]), team_a=team_a, team_b=team_b,
                    captains=(), players=players,
                    nicks={p.user_id: p.nickname for p in players}, remaining=[],
                    done=True, map=None, reserved=True,
                )
                restored.append(v)
                continue
            v = Veto(
                match_id=int(match_id), mode=str(data["mode"]), team_a=team_a, team_b=team_b,
                captains=tuple(int(x) for x in data.get("captains", [])), players=players,
                nicks={int(k): str(val) for k, val in data.get("nicks", {}).items()},
                remaining=[canonical_map_key(x) for x in data.get("remaining", [])],
                bans=[(canonical_map_key(x[0]), int(x[1]), bool(x[2])) for x in data.get("bans", [])],
                turn=int(data.get("turn", 0)), deadline=float(data.get("deadline", 0)),
                done=bool(data.get("done", False)), map=canonical_map_key(data.get("map")),
                created=float(data.get("created", time.time())),
                votes={int(x) for x in data.get("votes", [])},
                sides=tuple(data.get("sides", ["CT", "T"])),
                duel=bool(data.get("duel", False)),
                host=int(data["host"]) if data.get("host") is not None else None,
                game_ids={int(k): str(val) for k, val in data.get("game_ids", {}).items()},
                invalid_roster=bool(data.get("invalid_roster", False)) or len(team_a) != len(team_b),
                lobby_check_started=bool(data.get("lobby_check_started", False)),
                lobby_deadline=float(data.get("lobby_deadline", 0) or 0),
                lobby_ready={int(x) for x in data.get("lobby_ready", [])},
                tournament_match_id=(int(data["tournament_match_id"]) if data.get("tournament_match_id") is not None else None),
                tournament_game_no=int(data.get("tournament_game_no", 0)),
                host_after_veto=bool(data.get("host_after_veto", False)),
                series_best_of=int(data.get("series_best_of", 1)),
                series_veto=bool(data.get("series_veto", False)),
                series_maps=[canonical_map_key(x) for x in data.get("series_maps", [])],
                series_picks=[(canonical_map_key(x[0]), int(x[1]), bool(x[2])) for x in data.get("series_picks", [])],
            )
            # Состояние «поддержка открыта» намеренно не восстанавливаем: FSM MemoryStorage
            # очищается при перезапуске, поэтому всем игрокам возвращается экран матча.
            v.away.clear()
            vetos[v.match_id] = v
            restored.append(v)
        except Exception:
            logging.exception("mapveto: не удалось восстановить матч #%s; удаляю повреждённую запись", match_id)
            async with aiosqlite.connect(DB_PATH) as db:
                await db.execute("DELETE FROM active_matches WHERE match_id = ?", (match_id,))
                await db.commit()
    return restored


def resume_timer(bot: Bot, v: "Veto") -> None:
    """Возобновляет таймер бана после восстановления процесса."""
    if v.done or v.match_id in _tasks_by_match:
        return
    task = asyncio.create_task(_run(bot, v))
    _tasks.add(task)
    _tasks_by_match[v.match_id] = task
    def _finished(done_task):
        _tasks.discard(done_task)
        _tasks_by_match.pop(v.match_id, None)
    task.add_done_callback(_finished)


async def get_priority(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT captain_priority FROM players WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
    return bool(row[0]) if row else True


async def set_priority(user_id: int, value: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE players SET captain_priority = ? WHERE user_id = ?", (int(value), user_id))
        await db.commit()


async def get_host_priority(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT host_priority FROM players WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
    return bool(row[0]) if row else True


async def set_host_priority(user_id: int, value: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE players SET host_priority = ? WHERE user_id = ?", (int(value), user_id))
        await db.commit()


async def pick_host(players: list):
    """Хост матча: Premium-игрок с включённым приоритетом хоста (если их несколько — с наибольшим ELO),
    иначе просто игрок с наибольшим ELO."""
    pool = [p for p in players if await is_premium(p.user_id) and await get_host_priority(p.user_id)]
    return max(pool or players, key=lambda p: p.elo)


async def load_game_ids(user_ids: list) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        marks = ",".join("?" * len(user_ids))
        cur = await db.execute(f"SELECT user_id, game_id FROM players WHERE user_id IN ({marks})", list(user_ids))
        return {uid: gid for uid, gid in await cur.fetchall()}


async def pick_captain(team: list):
    """Случайный капитан. Приоритет у Premium-игроков, не отключивших его в настройках, но с шансом
    NON_PREMIUM_CAPTAIN_CHANCE (25%) капитаном становится кто-то из остальных (без Premium или с выключенным приоритетом)."""
    pool = [p for p in team if await is_premium(p.user_id) and await get_priority(p.user_id)]
    others = [p for p in team if p not in pool]
    if pool and others and random.random() < NON_PREMIUM_CAPTAIN_CHANCE:
        return random.choice(others)
    return random.choice(pool or team)


# ---------------------------------------------------------------- экран

def _name(key: str) -> str:
    return map_label(key)


BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MAPS_DIR = os.path.join(BASE_DIR, "assets", "maps")


def map_image_path(key: str | None) -> str | None:
    """Путь к изображению выбранной карты; отсутствующий файл не ломает матч."""
    canonical = canonical_map_key(key)
    if not canonical or canonical == DUEL_MAP:
        return None
    # Original map images supplied by the project owner. Extensions match the
    # actual file formats so Telegram receives the correct MIME type.
    extensions = {
        "rust": ".jpg",
        "sandstone": ".jpg",
        "province": ".webp",
        "zone9": ".jpg",
        "sakura": ".jpg",
    }
    extension = extensions.get(canonical)
    if not extension:
        return None
    path = os.path.join(MAPS_DIR, f"{canonical}{extension}")
    return path if os.path.isfile(path) else None


def _message_replaced(p, message_id: int) -> None:
    """Обновляет ID экрана у Searcher и блокировки матча в bot.py."""
    p.message_id = int(message_id)
    if on_message_replaced is not None:
        try:
            on_message_replaced(p.user_id, int(message_id), bool(p.has_photo))
        except Exception:
            logging.exception("mapveto: не удалось синхронизировать ID экрана игрока %s", p.user_id)


async def show_player_screen(bot: Bot, v: "Veto", p, replace_message_id: int | None = None,
                             force_new: bool = False) -> None:
    """Показывает финальный экран с картой-фото сверху либо обычный текст, если изображения нет."""
    text, kb = render(v, p)
    image_path = map_image_path(v.map) if not v.duel and v.done else None

    if image_path:
        # Уже отправленное фото обновляем через caption, сохраняя фото вверху сообщения.
        if p.has_photo and not force_new:
            try:
                await bot.edit_message_caption(
                    chat_id=p.chat_id, message_id=p.message_id,
                    caption=text, reply_markup=kb,
                )
                return
            except TelegramAPIError as exc:
                if "message is not modified" in str(exc).lower():
                    return
                logging.info("mapveto: фото-экран игрока %s недоступен, отправляю новый", p.user_id)

        try:
            caption = text
            overflow_text = None
            if len(caption) > 1024:
                # Caption Telegram ограничен 1024 символами; в таком случае фото получает
                # короткую подпись, а полный состав/инструкции идут отдельным сообщением ниже.
                overflow_text = text
                caption = t(p.lang, "veto_final", map=_name(v.map))
            p.has_photo = True
            sent = await bot.send_photo(
                chat_id=p.chat_id,
                photo=FSInputFile(image_path),
                caption=caption,
                reply_markup=kb,
            )
            old_ids = {int(p.message_id)}
            if replace_message_id is not None:
                old_ids.add(int(replace_message_id))
            _message_replaced(p, sent.message_id)
            # Удаляем прежний текстовый экран и, при возврате из поддержки, старое фото.
            for old_id in old_ids:
                if old_id == sent.message_id:
                    continue
                try:
                    await bot.delete_message(chat_id=p.chat_id, message_id=old_id)
                except TelegramAPIError:
                    pass
            if overflow_text:
                # Защитный случай для необычно длинных имён: кнопка поддержки должна
                # быть доступна и на полном текстовом сообщении, а не только на фото.
                try:
                    await bot.send_message(p.chat_id, overflow_text, reply_markup=kb)
                except TelegramAPIError:
                    logging.info("mapveto: не удалось отправить полный текст матча игроку %s", p.user_id)
            return
        except Exception:
            logging.exception("mapveto: не удалось отправить изображение карты %s игроку %s", v.map, p.user_id)

    # Фолбэк для отсутствующих картинок или недоступного media API.
    previous_id = int(p.message_id)
    target_id = int(replace_message_id if replace_message_id is not None else p.message_id)
    try:
        await bot.edit_message_text(text, chat_id=p.chat_id, message_id=target_id, reply_markup=kb)
        p.has_photo = False
        if target_id != p.message_id:
            _message_replaced(p, target_id)
        if previous_id != target_id:
            try:
                await bot.delete_message(chat_id=p.chat_id, message_id=previous_id)
            except TelegramAPIError:
                pass
    except TelegramAPIError:
        try:
            sent = await bot.send_message(p.chat_id, text, reply_markup=kb)
            old_ids = {previous_id, target_id}
            p.has_photo = False
            _message_replaced(p, sent.message_id)
            for old_id in old_ids:
                if old_id != sent.message_id:
                    try:
                        await bot.delete_message(chat_id=p.chat_id, message_id=old_id)
                    except TelegramAPIError:
                        pass
        except Exception:
            logging.exception("mapveto: не удалось показать финальный экран игроку %s", p.user_id)


def _short_nick(value: str, limit: int = 16) -> str:
    """Короткое имя для фото-карточки: Telegram caption ограничен 1024 символами."""
    value = str(value or "Игрок")
    if len(value) > limit:
        value = value[:limit - 1] + "…"
    return html.escape(value)


def _team_text(team: list, v: Veto, lang: str, compact: bool = False,
               include_ids: bool = False) -> str:
    """Состав команды. В карточке хоста ID указаны прямо рядом с никами."""
    lines = []
    for q in team:
        if include_ids:
            prefix = "👑 " if q.user_id in v.captains else "• "
            nick = _short_nick(q.nickname, limit=9)
            gid = v.game_ids.get(q.user_id)
            gid_text = html.escape(str(gid)) if gid is not None else ("нет ID" if lang != "en" else "no ID")
            lines.append(f"{prefix}{nick} — <code>{gid_text}</code>")
        else:
            lines.append(t(lang, "cap_line" if q.user_id in v.captains else "team_line",
                           nick=_short_nick(q.nickname) if compact else html.escape(q.nickname),
                           lvl=get_level(q.elo)))
    return "\n".join(lines)

def _game_mode_label(v: Veto, lang: str) -> str:
    """Название игрового режима по размеру матча: 2v2 — союзники, 4v4/5v5 — соревновательный."""
    team_size = len(v.team_a)
    if team_size == 2:
        return "Allies" if lang == "en" else "Союзники"
    if team_size in (4, 5):
        return "Competitive" if lang == "en" else "Соревновательный"
    return "Team fight" if lang == "en" else "Командный бой"


def _host_roster_text(v: Veto, lang: str) -> str:
    """Компактный список игровых ID по командам для единой фото-карточки хоста."""
    groups = (
        (side_label(v.sides[0], lang), v.team_a),
        (side_label(v.sides[1], lang), v.team_b),
    )
    lines: list[str] = []
    for team_label, team in groups:
        entries = []
        for player in team:
            gid = v.game_ids.get(player.user_id)
            gid_text = html.escape(str(gid)) if gid is not None else ("нет ID" if lang != "en" else "no ID")
            nick = _short_nick(player.nickname, limit=10)
            entries.append(f"{nick} — <code>{gid_text}</code>")
        lines.append(f"<b>{html.escape(team_label)}:</b> " + "; ".join(entries))
    return "\n".join(lines) or "—"


async def _notify_host_ready(bot: Bot, v: Veto) -> None:
    """Обновляет основную карточку матча у хоста; не отправляет отдельное текстовое сообщение.

    Так фото выбранной карты, список ID, инструкция, голосование за отмену и поддержка
    остаются под одним сообщением и на одном экране.
    """
    if v.host is None:
        return
    host = next((p for p in v.players if p.user_id == v.host), None)
    if host is None:
        return
    try:
        await show_player_screen(bot, v, host)
    except Exception:
        logging.exception("mapveto: не удалось обновить карточку хоста матча #%s", v.match_id)


def _host_lines(v: Veto, p) -> list:
    """Общие правила карты и сторон показываются всем участникам, инструкции хоста — отдельно."""
    if v.host is None:
        return ["", t(p.lang, "support_hint_card")]
    lang = p.lang
    team_size = len(v.team_a)
    side_rules: list[str] = []
    if not v.duel and team_size in (2, 4, 5):
        switch_after = 7 if team_size == 2 else 9
        target = 8 if team_size == 2 else 10
        own_side = v.sides[0] if p in v.team_a else v.sides[1]
        if lang == "en":
            mode_label = "Allies" if team_size == 2 else "Competitive"
            side_rules = [
                f"🎯 <b>{mode_label}:</b> your team starts as <b>{side_label(own_side, lang)}</b>; sides switch after <b>{switch_after}</b> played rounds; first to <b>{target}</b>."
            ]
        else:
            mode_label = "Союзники" if team_size == 2 else "Соревновательный"
            side_rules = [
                f"🎯 <b>{mode_label}:</b> твоя команда начинает за <b>{side_label(own_side, lang)}</b>; смена сторон после <b>{switch_after}</b> сыгранных раундов; игра до <b>{target}</b> победных раундов."
            ]
    if p.user_id == v.host:
        if lang == "en":
            return [
                "", "👑 <b>YOU ARE THE HOST</b> · 🔒 <b>Invite-only lobby</b>.",
                "Players add you and send <code>.</code> in the game's private chat. Invite everyone by the IDs above; do not invite yourself.",
                *side_rules,
                "📸 After the game, send the score screenshot here — the bot shares it with everyone.",
                "💬 Trouble joining? Tap <b>Support</b> below.",
            ]
        return [
            "", "👑 <b>ТЫ — ХОСТ</b> · 🔒 <b>Только по приглашению</b>.",
            "Игроки добавят тебя в друзья и пришлют <code>.</code> в игровом ЛС. Пригласи всех по ID выше; себя не приглашай.",
            *side_rules,
            "📸 После игры пришли сюда скрин счёта — бот покажет его всем игрокам.",
            "💬 Проблема со входом? Нажми <b>Поддержка</b> ниже.",
        ]
    gid = v.game_ids.get(v.host)
    if gid is None:
        return ["", "🏠 <b>Хост матча:</b> " + html.escape(v.nicks.get(v.host, "Хост")) +
                " · игровой ID не указан.", *side_rules, "", t(lang, "support_hint_card")]
    return ["", t(lang, "host_other_card", nick=_short_nick(v.nicks.get(v.host, "Хост")),
                  gid=html.escape(str(gid))), *side_rules, "", t(lang, "support_hint_card")]


def _support_row(lang: str) -> list:
    """Кнопка «Поддержка» на экране матча (открывает обычный раздел поддержки, см. support.py)."""
    return [InlineKeyboardButton(text=t(lang, "m_support"), callback_data="menu:support")]


def render(v: Veto, p) -> tuple:
    """(текст, клавиатура) экрана бана для конкретного игрока."""
    lang = p.lang
    if v.duel:
        lines = [t(lang, "duel_head", a=html.escape(v.nicks[v.team_a[0].user_id]), b=html.escape(v.nicks[v.team_b[0].user_id]),
                   map=_name(v.map))]
        if v.host in v.game_ids:
            others = [u for u in v.nicks if u != v.host]
            if p.user_id == v.host:
                gid = v.game_ids.get(others[0], "—") if others else "—"
                lines += ["", t(lang, "duel_host_you", gid=html.escape(str(gid)))]
            else:
                lines += ["", t(lang, "duel_host_other", nick=html.escape(v.nicks[v.host]),
                                gid=html.escape(str(v.game_ids[v.host])))]
        if v.host is not None:
            lines += _host_lines(v, p)
        rows = [[InlineKeyboardButton(
            text=("✔️ " if p.user_id in v.votes else "") + t(lang, "veto_cancel_b", n=v.vote_count(), need=v.need_votes()),
            callback_data=f"veto:cancel:{v.match_id}")], _support_row(lang)]
        return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)
    # Финальная карточка отправляется как одно фото-сообщение с caption и кнопками.
    # Укорачиваем только отображаемые имена, чтобы полный блок поместился в лимит Telegram 1024 символа.
    compact = bool(v.done)
    host_view = bool(v.done and p.user_id == v.host)
    if host_view:
        lines = [
            f"✅ <b>Матч найден! {html.escape(v.mode)}</b> · 🎮 <b>{_game_mode_label(v, lang)}</b>",
            f"\n<b>{side_label(v.sides[0], lang)}</b>\n" + _team_text(v.team_a, v, lang, compact=True, include_ids=True),
            f"\n\n<b>{side_label(v.sides[1], lang)}</b>\n" + _team_text(v.team_b, v, lang, compact=True, include_ids=True),
        ]
    else:
        lines = [t(lang, "veto_head", mode=v.mode, game_mode=_game_mode_label(v, lang),
                   a=_team_text(v.team_a, v, lang, compact=compact),
                   b=_team_text(v.team_b, v, lang, compact=compact),
                   sa=side_label(v.sides[0], lang), sb=side_label(v.sides[1], lang))]
    bans = [t(lang, "veto_ban_line", map=_name(key),
              nick=_short_nick(v.nicks.get(uid, "Игрок")) if compact else html.escape(v.nicks.get(uid, "Игрок")))
            + (" ⏱" if auto else "") for key, uid, auto in v.bans]
    if bans and not host_view:
        lines += ["", *bans]
    if v.series_veto and not host_view:
        if v.series_picks:
            lines += ["", "<b>Пики карт:</b>"]
            for key, uid, auto in v.series_picks:
                lines.append(f"🗺 {_name(key)} — {html.escape(v.nicks.get(uid, str(uid)))}" + (" ⏱" if auto else ""))
    rows = []
    if v.done:
        if host_view:
            lines += ["", (f"✅ <b>Map: {_name(v.map)}</b>" if lang == "en" else f"✅ <b>Карта: {_name(v.map)}</b>")]
        else:
            lines += ["", t(lang, "veto_final", map=_name(v.map))]
        mine = v.sides[0] if p in v.team_a else v.sides[1]
        lines += [t(lang, "veto_side", side=side_label(mine, lang))]
        lines += _host_lines(v, p)
    else:
        left = max(0, math.ceil(v.deadline - time.time()))
        cap = v.captains[v.turn % len(v.captains)]
        map_lines = "\n".join("• " + _name(k) for k in v.remaining)
        lines += ["", t(lang, "veto_left", maps=map_lines), ""]
        if p.user_id == cap:
            lines.append(t(lang, "veto_your_turn", s=left))
            action = "ban"
            if v.series_veto:
                action = "ban" if (v.series_best_of == 3 and v.turn < 2) else "pick"
                lines.append("🚫 Выбери карту для бана:" if action == "ban" else "🗺 Выбери карту для пика:")
            prefix = "🚫 " if action == "ban" else "🗺 "
            # Каждая карта — отдельная строка, а не пять кнопок в один горизонтальный ряд.
            rows.extend([[InlineKeyboardButton(text=prefix + _name(k), callback_data=f"veto:ban:{v.match_id}:{k}")]
                         for k in v.remaining])
        else:
            action = "банит" if (not v.series_veto or (v.series_best_of == 3 and v.turn < 2)) else "пикает"
            if v.series_veto:
                lines.append(f"Капитан команды {1 if v.turn % 2 == 0 else 2} {action} карту.")
            lines.append(t(lang, "veto_wait", nick=html.escape(v.nicks[cap]), s=left))
    # кнопка отмены матча — у всех игроков на любом этапе; показывает, сколько голосов набрано
    voted = "✔️ " if p.user_id in v.votes else ""
    rows.append([InlineKeyboardButton(
        text=voted + t(lang, "veto_cancel_b", n=v.vote_count(), need=v.need_votes()),
        callback_data=f"veto:cancel:{v.match_id}")])
    rows.append(_support_row(lang))
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


async def refresh(bot: Bot, v: Veto) -> None:
    """Перерисовывает экран бана у всех игроков матча."""
    async def one(p):
        if p.user_id in v.away:      # игрок в поддержке: не затираем её экран, матч покажется при возврате
            return
        try:
            if v.done and not v.duel and v.map:
                await show_player_screen(bot, v, p)
            else:
                text, kb = render(v, p)
                await bot.edit_message_text(text, chat_id=p.chat_id, message_id=p.message_id, reply_markup=kb)
        except TelegramAPIError:
            pass        # сообщение удалено / игрок заблокировал бота
        except Exception:
            logging.exception("mapveto: не удалось обновить экран игрока %s в матче #%s", p.user_id, v.match_id)

    await asyncio.gather(*(one(p) for p in list(v.players)))


# ---------------------------------------------------------------- ход бана

async def _apply_ban(bot: Bot, v: Veto, key: str, by, turn=None) -> str:
    """by — user_id капитана или None (таймер). Ошибка сохранения отменяет матч, а не оставляет его зависшим."""
    try:
        async with v.lock:
            if v.done or key not in v.remaining:
                return "bad"
            if turn is not None and turn != v.turn:
                return "bad"
            cap = v.captains[v.turn % len(v.captains)]
            if by is not None and by != cap:
                return "notcap"
            v.remaining.remove(key)
            auto = by is None
            if v.series_veto:
                action = "ban" if (v.series_best_of == 3 and v.turn < 2) else "pick"
                if action == "ban":
                    v.bans.append((key, cap, auto))
                else:
                    v.series_picks.append((key, cap, auto))
                    v.series_maps.append(key)
            else:
                v.bans.append((key, cap, auto))
            v.turn += 1
            if v.series_veto and v.turn >= 4:
                # Оставшаяся карта — decider. Карты уже сохранены в порядке матча.
                if len(v.remaining) == 1:
                    v.series_maps.append(v.remaining[0])
                if len(v.series_maps) != v.series_best_of:
                    raise RuntimeError("повреждён порядок карт BO-серии")
                v.done, v.map = True, v.series_maps[0]
                if v.tournament_match_id is not None:
                    async with aiosqlite.connect(DB_PATH) as db:
                        await db.execute("UPDATE tournament_matches SET maps_json=? WHERE id=?",
                                         (json.dumps(v.series_maps, ensure_ascii=False), int(v.tournament_match_id)))
                        await db.commit()
            elif len(v.remaining) == 1:
                v.done, v.map = True, v.remaining[0]
            if v.done:
                if v.host is None or v.host_after_veto:
                    v.host = (await pick_host(v.players)).user_id
                    v.game_ids = await load_game_ids([p.user_id for p in v.players])
                    v.host_after_veto = False
            else:
                v.deadline = time.time() + BAN_SECONDS
            await persist(v)
            await refresh(bot, v)
            # refresh может заменить текстовое сообщение на фотокарточку карты и выдать новые message_id.
            await persist(v)
        if v.done and not v.duel and v.map:
            await _notify_host_ready(bot, v)
            if on_map_ready is not None and v.tournament_match_id is None:
                try:
                    await on_map_ready(bot, v)
                except Exception:
                    logging.exception("mapveto: не удалось запустить проверку входа в лобби для матча #%s", v.match_id)
        return "ok"
    except Exception:
        logging.exception("mapveto: не удалось сохранить ход бана в матче #%s", v.match_id)
        if on_cancel is not None and v.match_id in vetos:
            try:
                await on_cancel(bot, v.match_id, "match_cancelled_admin")
            except Exception:
                logging.exception("mapveto: ошибка отмены матча #%s после сбоя сохранения", v.match_id)
                await discard(v.match_id)
        else:
            await discard(v.match_id)
        return "bad"



async def _run(bot: Bot, v: Veto) -> None:
    """Таймер: раз в TICK_SECONDS обновляет экран, по истечении времени банит случайную карту."""
    try:
        while not v.done:
            left = v.deadline - time.time()
            if left <= 0:
                await _apply_ban(bot, v, random.choice(v.remaining), None, v.turn)
                continue
            await asyncio.sleep(min(TICK_SECONDS, left))
            if not v.done and v.deadline - time.time() > 0:
                await refresh(bot, v)
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.exception("mapveto: ошибка таймера бана карт в матче #%s", v.match_id)
        # Не оставляем игроков заблокированными в матче без работающего таймера.
        if on_cancel is not None and v.match_id in vetos:
            try:
                await on_cancel(bot, v.match_id, "match_cancelled_admin")
            except Exception:
                logging.exception("mapveto: не удалось безопасно отменить повреждённый матч #%s", v.match_id)
                await discard(v.match_id)
        else:
            await discard(v.match_id)


async def start(bot: Bot, match_id: int, mode: str, team_a: list, team_b: list, *,
                tournament_match_id: int | None = None, tournament_game_no: int = 0,
                fixed_captains: tuple[int, int] | None = None, host_after_veto: bool = False,
                series_best_of: int = 1, preselected_map: str | None = None) -> Veto:
    """Запускает бан карт и сохраняет матч до отправки экранов игрокам."""
    players = team_a + team_b
    try:
        if len(team_a) < 2 or len(team_b) < 2:
            raise ValueError("режим 1v1 отключён; в каждой команде должно быть минимум 2 игрока")
        if len(team_a) == 1:        # legacy-ветка отключённого режима 1v1
            v = Veto(match_id=match_id, mode=mode, team_a=team_a, team_b=team_b, captains=(), players=players,
                     nicks={p.user_id: p.nickname for p in players}, remaining=[], done=True, map=DUEL_MAP, duel=True,
                     tournament_match_id=tournament_match_id, tournament_game_no=tournament_game_no)
            v.host = (await pick_host(players)).user_id
            v.game_ids = await load_game_ids([p.user_id for p in players])
            vetos[match_id] = v
            await persist(v)
            await refresh(bot, v)
            await _notify_host_ready(bot, v)
            if on_map_ready is not None and tournament_match_id is None:
                try:
                    await on_map_ready(bot, v)
                except Exception:
                    logging.exception("mapveto: не удалось запустить проверку входа в лобби для дуэли #%s", v.match_id)
            return v
        if fixed_captains:
            cap_ids = {p.user_id for p in team_a}, {p.user_id for p in team_b}
            if fixed_captains[0] not in cap_ids[0] or fixed_captains[1] not in cap_ids[1]:
                raise ValueError("фиксированные капитаны должны входить в свои команды")
            cap_a, cap_b = fixed_captains
        else:
            cap_a, cap_b = (await pick_captain(team_a)).user_id, (await pick_captain(team_b)).user_id
        v = Veto(match_id=match_id, mode=mode, team_a=team_a, team_b=team_b,
                 captains=(cap_a, cap_b), players=players,
                 nicks={p.user_id: p.nickname for p in players}, remaining=list(MAPS),
                 tournament_match_id=tournament_match_id, tournament_game_no=tournament_game_no,
                 host_after_veto=host_after_veto, series_best_of=int(series_best_of or 1),
                 series_veto=bool(tournament_match_id is not None and int(series_best_of or 1) in (3, 5)))
        side_a = random.choice(["CT", "T"])
        v.sides = (side_a, other_side(side_a))
        if preselected_map:
            picked = canonical_map_key(preselected_map)
            if picked not in MAPS:
                raise ValueError("неизвестная карта из сохранённого BO-пика")
            v.done, v.map = True, picked
            v.host = (await pick_host(players)).user_id
            v.game_ids = await load_game_ids([p.user_id for p in players])
            v.host_after_veto = False
        else:
            v.deadline = time.time() + BAN_SECONDS
            if not host_after_veto:
                v.host = (await pick_host(players)).user_id
                v.game_ids = await load_game_ids([p.user_id for p in players])
        vetos[match_id] = v
        await persist(v)
        await refresh(bot, v)
        if v.done:
            await _notify_host_ready(bot, v)
        else:
            resume_timer(bot, v)
        return v
    except Exception:
        logging.exception("mapveto: не удалось запустить матч #%s", match_id)
        await discard(match_id)
        raise


async def discard(match_id: int) -> None:
    """Завершает матч, останавливает таймер и удаляет сохранённое состояние."""
    v = vetos.get(match_id)
    if v is not None:
        # Синхронизируемся с уже выполняющимся баном/голосованием: иначе их persist()
        # мог бы выполниться после DELETE и воскресить уже завершённый матч в SQLite.
        async with v.lock:
            v.done = True
            vetos.pop(match_id, None)
    task = _tasks_by_match.pop(match_id, None)
    if task is not None and task is not asyncio.current_task():
        task.cancel()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM active_matches WHERE match_id = ?", (match_id,))
        await db.commit()


async def drop_player(user_id: int) -> list[int]:
    """Удаляет игрока из всех частей состава и возвращает ID затронутых матчей."""
    affected = []
    for match_id, v in list(vetos.items()):
        if not any(p.user_id == user_id for p in v.players):
            continue
        affected.append(match_id)
        async with v.lock:
            v.players = [p for p in v.players if p.user_id != user_id]
            v.team_a = [p for p in v.team_a if p.user_id != user_id]
            v.team_b = [p for p in v.team_b if p.user_id != user_id]
            v.nicks.pop(user_id, None)
            v.votes.discard(user_id)
            v.away.discard(user_id)
            v.game_ids.pop(user_id, None)
            v.captains = tuple(cap for cap in v.captains if cap != user_id)
            if v.host == user_id:
                v.host = None
            # Без замены участника команды становятся неравными. Такой матч нельзя
            # безопасно засчитать, поэтому помечаем его завершённым и отменяем в bot.py.
            v.done = True
            v.invalid_roster = True
            await persist(v)
    return affected


@router.callback_query(F.data.regexp(r"^veto:ban:\d+:\w+$"))
async def ban_click(call: CallbackQuery):
    _, _, match_id, key = call.data.split(":")
    lang = await i18n.get_lang(call.from_user.id)
    v = vetos.get(int(match_id))
    if v is None or v.done:
        await call.answer(t(lang, "stale"), show_alert=True)
        return
    result = await _apply_ban(call.bot, v, key, call.from_user.id)
    if result == "notcap":
        await call.answer(t(lang, "veto_not_captain"), show_alert=True)
    elif result == "bad":
        await call.answer(t(lang, "stale"))
    else:
        await call.answer()


@router.callback_query(F.data.regexp(r"^veto:cancel:\d+$"))
async def cancel_click(call: CallbackQuery):
    """Голос за отмену матча (повторное нажатие забирает голос)."""
    uid = call.from_user.id
    lang = await i18n.get_lang(uid)
    v = vetos.get(int(call.data.split(":")[2]))
    if v is None or uid not in {p.user_id for p in v.players}:
        await call.answer(t(lang, "stale"), show_alert=True)
        return
    try:
        async with v.lock:
            if uid in v.votes:
                v.votes.discard(uid)
                toast = "veto_vote_off"
            else:
                v.votes.add(uid)
                toast = "veto_vote_on"
            await persist(v)
            reached = v.vote_count() >= v.need_votes()
            if not reached:
                await refresh(call.bot, v)
                await persist(v)  # refresh мог заменить message_id на фото-сообщение
    except Exception:
        logging.exception("mapveto: не удалось сохранить голос за отмену матча #%s", v.match_id)
        if on_cancel is not None:
            await on_cancel(call.bot, v.match_id, "match_cancelled_admin")
        else:
            await discard(v.match_id)
        await call.answer(t(lang, "stale"), show_alert=True)
        return
    if reached:
        await call.answer()
        if on_cancel is not None:
            await on_cancel(call.bot, v.match_id, "match_cancelled_votes")
        return
    await call.answer(t(lang, toast, n=v.vote_count(), need=v.need_votes()))



@router.callback_query(F.data.startswith("veto:"))
async def veto_stale(call: CallbackQuery):
    await call.answer(t(await i18n.get_lang(call.from_user.id), "stale"), show_alert=True)


i18n._T.update({
    "support_hint": (
        "💬 <b>Поддержка нужна</b>, если хост не принял игроков в друзья, не создал лобби или игроки не могут зайти в лобби. "
        "Нажми «Поддержка»: администратор сможет отменить матч, и все игроки смогут вернуться в главное меню.",
        "💬 <b>Contact support</b> if the host did not accept players as friends, did not create the lobby, or players cannot join it. "
        "Tap “Support”: an administrator can cancel the match so everyone can return to the main menu."),
    "support_hint_card": (
        "💬 Не можешь войти в лобби или хост не собрал игроков? Нажми «Поддержка» — администратор поможет или отменит матч.",
        "💬 Can't join the lobby or the host did not gather the players? Tap “Support” — an admin can help or cancel the match."),
    "host_you_card": (
        "👑 <b>Ты — хост.</b> Полный список игровых ID и инструкцию отправил тебе в личные сообщения бота. После игры пришли сюда скриншот счёта.",
        "👑 <b>You are the host.</b> The full in-game ID list and instructions were sent to your bot private chat. Send the score screenshot here after the game."),
    "host_other_card": (
        "🏠 <b>Хост: {nick}</b> · игровой ID: <code>{gid}</code>. Добавь его в друзья, отправь <code>.</code> в игровом ЛС и дождись приглашения в закрытое лобби.",
        "🏠 <b>Host: {nick}</b> · in-game ID: <code>{gid}</code>. Add them as a friend, send <code>.</code> in the game's private chat and wait for an invite to the private lobby."),
    "duel_head": (
        "🎯 <b>Дуэль 1v1 · аимка</b>\n\n<b>{a}</b>  VS  <b>{b}</b>\n\n🗺 Карта: <b>{map}</b> (командный бой)\n"
        "🔒 Лобби: закрытое\n\nℹ️ Это разминка: статистика, K/D и ELO не меняются.\n\n🔒 Выйти из матча нельзя, пока он не завершится.",
        "🎯 <b>Duel 1v1 · aim</b>\n\n<b>{a}</b>  VS  <b>{b}</b>\n\n🗺 Map: <b>{map}</b> (team fight)\n"
        "🔒 Lobby: closed\n\nℹ️ This is a warm-up: stats, K/D and ELO do not change.\n\n🔒 You can't leave the match until it ends."),
    "duel_host_you": (
        "🏠 <b>Ты хост дуэли</b>\n\n1️⃣ Создай в Standoff 2 <b>закрытое лобби</b> и поставь доступ <b>«Только по приглашению»</b> — не «Любой друг».\n"
        "2️⃣ Выбери <b>Командный бой</b> и карту <b>Training Outside</b>. Добавь соперника по игровому ID <code>{gid}</code> и пригласи его в комнату.\n"
        "3️⃣ После боя отправь сюда, в чат с ботом, <b>скриншот результата</b>. Бот покажет его сопернику.",
        "🏠 <b>You are the duel host</b>\n\n1️⃣ Create a <b>private lobby</b> in Standoff 2 and set access to <b>Invite only</b>, not <b>Any friend</b>.\n"
        "2️⃣ Select <b>Team Fight</b> and <b>Training Outside</b>. Add your opponent using in-game ID <code>{gid}</code> and invite them.\n"
        "3️⃣ After the fight, send the <b>result screenshot</b> in this bot chat. The bot will show it to your opponent."),
    "duel_host_other": (
        "🏠 <b>Хост: {nick}</b>\n🆔 Игровой ID хоста: <code>{gid}</code>\n\n1️⃣ Добавь хоста в друзья по ID и прими его заявку.\n"
        "2️⃣ Отправь ему <code>.</code> в личные сообщения <b>в игре</b>, чтобы он понял, кто добавился.\n"
        "3️⃣ Дождись приглашения в <b>закрытое лобби (только по приглашению)</b>. Не ищи комнату в открытом списке.\n"
        "4️⃣ После боя хост отправит скриншот результата.",
        "🏠 <b>Host: {nick}</b>\n🆔 Host in-game ID: <code>{gid}</code>\n\n1️⃣ Add the host by ID and accept their request.\n"
        "2️⃣ Send <code>.</code> in the game's private chat so they know it's you.\n"
        "3️⃣ Wait for an invite to the <b>private lobby (invite only)</b>. Do not look for a public room.\n"
        "4️⃣ After the fight the host sends the result screenshot."),
    "duel_ended": (
        "🏁 Дуэль завершена: хост отправил результат сопернику. Можешь вернуться в меню.",
        "🏁 The duel is over: the host sent the result to the opponent. You can go back to the menu."),
    "duel_result": (
        "🎯 Результат дуэли от хоста <b>{nick}</b>\nЭто разминка — статистика и ELO не изменились.",
        "🎯 Duel result from the host <b>{nick}</b>\nThis is a warm-up — stats and ELO did not change."),
    "st_host": ("🏠 Приоритет хоста: <b>{v}</b>", "🏠 Host priority: <b>{v}</b>"),
    "b_host": ("🏠 Приоритет хоста", "🏠 Host priority"),
    "host_need_premium": ("Приоритет хоста доступен только с Premium.", "Host priority requires Premium."),
    "host_on_done": ("✅ Приоритет хоста включён: в первую очередь хостом выбирают Premium-игроков.",
                     "✅ Host priority is on: Premium players are picked as host first."),
    "host_off_done": ("✅ Приоритет хоста выключен: хостом становится игрок с наибольшим ELO.",
                      "✅ Host priority is off: the player with the highest ELO becomes the host."),
    "host_lobby": ("Режим — <b>{mode}</b>, карта — <b>{map}</b>, доступ — <b>закрытое, только по приглашению</b>",
                   "Mode — <b>{mode}</b>, map — <b>{map}</b>, access — <b>private, invite only</b>"),
    "host_inv_all": ("Пригласи в лобби ВСЕХ игроков по их игровым ID.", "Invite ALL players to the lobby by their in-game IDs."),
    "host_you": (
        "🏠 <b>ТЫ — ХОСТ МАТЧА</b>\n{lobby}\n\n"
        "🔒 <b>Создай закрытое лобби</b> в Standoff 2. В настройке доступа выбери <b>«Только по приглашению»</b>, а не «Любой друг».\n"
        "Выставь указанные выше режим и карту.\n\n"
        "👥 <b>КАК СОБРАТЬ ИГРОКОВ</b>\n"
        "1️⃣ Остальные игроки добавят тебя в друзья по ID и отправят <code>.</code> в личные сообщения <b>в игре</b>, чтобы ты понял, кто именно добавился.\n"
        "2️⃣ Открой список друзей, найди игроков по ID из списка ниже и пригласи <b>ВСЕХ остальных</b> в лобби. Строка «ТЫ (ХОСТ)» — это ты, себя приглашать не нужно. Перед стартом проверь состав.\n\n"
        "📸 <b>ПОСЛЕ ИГРЫ</b>\n"
        "3️⃣ Отправь сюда, в чат с ботом, <b>скриншот итогового счёта</b>. Бот автоматически отправит этот скриншот всем остальным участникам матча.\n\n"
        "🆔 <b>СПИСОК ИГРОКОВ ПО КОМАНДАМ</b>\n{ids}",
        "🏠 <b>YOU ARE THE MATCH HOST</b>\n{lobby}\n\n"
        "🔒 <b>Create a private lobby</b> in Standoff 2. Set access to <b>Invite only</b>, not <b>Any friend</b>.\n"
        "Set the mode and map shown above.\n\n"
        "👥 <b>HOW TO INVITE PLAYERS</b>\n"
        "1️⃣ The other players will add you by ID and send <code>.</code> in the game's private chat so you can identify them.\n"
        "2️⃣ Open your friends list, find players by the IDs below and invite <b>ALL other players</b> to the lobby. The <b>YOU (HOST)</b> row is you — do not invite yourself. Check the roster before starting.\n\n"
        "📸 <b>AFTER THE MATCH</b>\n"
        "3️⃣ Send the <b>final-score screenshot</b> in this bot chat. The bot will automatically send it to all other match participants.\n\n"
        "🆔 <b>PLAYER IDS BY TEAM</b>\n{ids}"),
    "host_dm_ready": (
        "🏠 <b>ТЫ — ХОСТ МАТЧА</b>\nРежим: <b>{mode}</b>\nКарта: <b>{map}</b>\n"
        "🔒 <b>Лобби: закрытое, только по приглашению</b>\n\n"
        "1️⃣ Создай закрытое лобби в Standoff 2 и поставь доступ <b>«Только по приглашению»</b>, не «Любой друг». Выставь указанные режим и карту.\n"
        "2️⃣ Остальные игроки добавят тебя в друзья по ID и отправят <code>.</code> в личные сообщения <b>в игре</b>, чтобы ты понял, кто добавился.\n"
        "3️⃣ Открой список друзей, найди каждого другого игрока по ID ниже и пригласи <b>всех</b> в лобби. Себя приглашать не нужно; перед стартом проверь состав.\n\n"
        "📸 <b>После игры</b> отправь сюда, в чат с ботом, <b>скриншот итогового счёта</b>. Бот автоматически покажет его всем остальным участникам матча.\n\n"
        "🆔 <b>Все ID по командам:</b>\n{ids}\n\n{support}",
        "🏠 <b>YOU ARE THE MATCH HOST</b>\nMode: <b>{mode}</b>\nMap: <b>{map}</b>\n"
        "🔒 <b>Lobby: private, invite only</b>\n\n"
        "1️⃣ Create a private lobby in Standoff 2 and set access to <b>Invite only</b>, not <b>Any friend</b>. Set the mode and map above.\n"
        "2️⃣ The other players will add you by ID and send <code>.</code> in the game's private chat so you can identify them.\n"
        "3️⃣ Open your friends list, find each other player by the IDs below and invite <b>everyone</b> to the lobby. Do not invite yourself; check the roster before starting.\n\n"
        "📸 <b>After the match</b>, send the <b>final-score screenshot</b> in this bot chat. The bot will automatically show it to all other match participants.\n\n"
        "🆔 <b>All IDs by team:</b>\n{ids}\n\n{support}"),
    "host_other": (
        "🏠 <b>Хост матча: {nick}</b>\n🆔 Игровой ID хоста: <code>{gid}</code>\n{lobby}\n\n"
        "1️⃣ Добавь хоста в друзья по ID и прими его заявку.\n"
        "2️⃣ Отправь ему <code>.</code> в личные сообщения <b>в игре</b>, чтобы он понял, кто добавился.\n"
        "3️⃣ Дождись приглашения в <b>закрытое лобби — вход только по приглашению</b>.\n"
        "4️⃣ Прими приглашение и проверь режим и карту. После игры хост отправит скриншот боту, а бот покажет его всем игрокам.",
        "🏠 <b>Match host: {nick}</b>\n🆔 Host in-game ID: <code>{gid}</code>\n{lobby}\n\n"
        "1️⃣ Add the host by ID and accept the request.\n"
        "2️⃣ Send <code>.</code> in the game's private chat so the host knows it's you.\n"
        "3️⃣ Wait for an invite to the <b>private lobby — invite only</b>.\n"
        "4️⃣ Accept the invite and check the mode and map. After the match, the host sends the screenshot to the bot and the bot shares it with all players."),
    "st_cap": ("👑 Приоритет капитана: <b>{v}</b>", "👑 Captain priority: <b>{v}</b>"),
    "b_cap": ("👑 Приоритет капитана", "👑 Captain priority"),
    "cap_on": ("вкл", "on"),
    "cap_off": ("выкл", "off"),
    "cap_need_premium": ("Приоритет капитана доступен только с Premium.", "Captain priority requires Premium."),
    "cap_on_done": ("✅ Приоритет капитана включён: в первую очередь капитаном выбирают Premium-игроков.",
                    "✅ Captain priority is on: Premium players are picked as captains first."),
    "cap_off_done": ("✅ Приоритет капитана выключен: капитан выбирается случайно.",
                     "✅ Captain priority is off: the captain is picked at random."),
    "cap_line": ("👑 {nick} (ур. {lvl})", "👑 {nick} (lvl {lvl})"),
    "veto_head": (
        "✅ <b>Матч найден! {mode}</b> · 🎮 <b>{game_mode}</b>\n\n<b>Команда {sa}</b>\n{a}\n\n<b>Команда {sb}</b>\n{b}\n\n🗺 <b>Бан карт</b>",
        "✅ <b>Match found! {mode}</b> · 🎮 <b>{game_mode}</b>\n\n<b>Team {sa}</b>\n{a}\n\n<b>Team {sb}</b>\n{b}\n\n🗺 <b>Map ban</b>"),
    "veto_side": ("🎯 Твоя команда стартует за: <b>{side}</b>", "🎯 Your team starts as: <b>{side}</b>"),
    "veto_ban_line": ("🚫 {map} — банит {nick}", "🚫 {map} — banned by {nick}"),
    "veto_left": ("Доступные карты:\n{maps}", "Available maps:\n{maps}"),
    "veto_your_turn": (
        "🎯 <b>Ты капитан — забань карту!</b>\nОсталось {s} с, потом карта забанится случайно.",
        "🎯 <b>You are the captain — ban a map!</b>\n{s} s left, then a random map gets banned."),
    "veto_wait": ("⏳ Капитан <b>{nick}</b> банит карту · {s} с", "⏳ Captain <b>{nick}</b> is banning a map · {s} s"),
    "veto_final": (
        "✅ <b>Играем на карте: {map}</b>\n\n🔒 Выйти из матча нельзя, пока он не завершится.",
        "✅ <b>Map: {map}</b>\n\n🔒 You can't leave the match until it ends."),
    "veto_cancel_b": ("❌ Отменить матч ({n}/{need})", "❌ Cancel match ({n}/{need})"),
    "veto_vote_on": ("Голос за отмену засчитан ({n}/{need})", "Your vote to cancel is counted ({n}/{need})"),
    "veto_vote_off": ("Голос за отмену снят ({n}/{need})", "Your vote to cancel was withdrawn ({n}/{need})"),
    "match_cancelled_votes": (
        "❌ Матч отменён по голосованию игроков. Можешь вернуться в меню.",
        "❌ The match was cancelled by player vote. You can go back to the menu."),
    "match_cancelled_admin": (
        "❌ Матч отменён администратором. Можешь вернуться в меню.",
        "❌ The match was cancelled by an administrator. You can go back to the menu."),
    "veto_not_captain": ("Сейчас банит другой капитан", "It's not your turn to ban"),
})