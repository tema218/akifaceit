"""Тестовые данные: ELO, случайный K/D и случайная история матчей на картах.

Запуск (бота лучше остановить):  python seed_test_data.py [путь_к_players.db]

Скрипт можно запускать повторно: старые матчи этих игроков удаляются и генерируются заново.
Если игрока с таким ником нет в базе, создаётся тестовая запись с выдуманными user_id и game_id.
"""
import random
import sqlite3
import sys
from datetime import datetime, timedelta

from elo import calc_elo_change

DB_PATH = sys.argv[1] if len(sys.argv) > 1 else "players.db"

MAPS = ["Sandstone", "Rust", "Province", "Zone 9", "Sakura"]
MODES = [1, 2, 4, 5]          # доступные размеры команды; 3v3 отключён
MODE_WEIGHTS = [1, 3, 3, 2]  # 1v1 встречается реже

# elo — итоговое ELO игрока; kpr/dpr — диапазоны убийств/смертей за раунд
PLAYERS = [
    {"nickname": "akkima", "elo": 2222, "matches": 26, "win_rate": 0.72,
     "kpr": (0.75, 1.30), "dpr": (0.45, 0.85)},
]

CREATE_MATCHES = """CREATE TABLE IF NOT EXISTS matches (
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


def ensure_player(db: sqlite3.Connection, nickname: str, fake_index: int) -> int:
    row = db.execute("SELECT user_id FROM players WHERE lower(nickname) = lower(?)", (nickname,)).fetchone()
    if row:
        return row[0]
    user_id = 900_000_000 + fake_index
    db.execute(
        "INSERT INTO players (user_id, nickname, game_id) VALUES (?, ?, ?)",
        (user_id, nickname, str(90_000_000 + fake_index)),
    )
    print(f"  создана тестовая запись для «{nickname}» (user_id={user_id})")
    return user_id


def gen_matches(p: dict) -> list[dict]:
    now = datetime.now()
    start = now - timedelta(days=6)
    times = sorted(start + (now - start) * random.random() for _ in range(p["matches"]))
    result = []
    for played_at in times:
        won = random.random() < p["win_rate"]
        loser_rounds = random.randint(0, 12)
        rw, rl = (13, loser_rounds) if won else (loser_rounds, 13)
        rounds = rw + rl
        kills = round(rounds * random.uniform(*p["kpr"]) * (1.0 if won else 0.85))
        deaths = round(rounds * random.uniform(*p["dpr"]) * (0.85 if won else 1.1))
        result.append({
            "map": random.choice(MAPS),
            "mode": random.choices(MODES, MODE_WEIGHTS)[0],
            "won": int(won), "kills": kills, "deaths": deaths,
            "rounds_won": rw, "rounds_lost": rl,
            "elo_change": calc_elo_change(won, kills, deaths, rw, rl),
            "played_at": played_at.strftime("%Y-%m-%d %H:%M:%S"),
        })
    return result


def main():
    db = sqlite3.connect(DB_PATH)
    db.execute(CREATE_MATCHES)
    db.execute("CREATE INDEX IF NOT EXISTS idx_matches_user ON matches(user_id, played_at)")
    for idx, p in enumerate(PLAYERS, start=1):
        user_id = ensure_player(db, p["nickname"], idx)
        matches = gen_matches(p)
        db.execute("DELETE FROM matches WHERE user_id = ?", (user_id,))
        db.executemany(
            "INSERT INTO matches (user_id, map, mode, won, kills, deaths, rounds_won, rounds_lost, "
            "elo_change, played_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(user_id, m["map"], m["mode"], m["won"], m["kills"], m["deaths"], m["rounds_won"],
              m["rounds_lost"], m["elo_change"], m["played_at"]) for m in matches],
        )
        wins = sum(m["won"] for m in matches)
        kills = sum(m["kills"] for m in matches)
        deaths = sum(m["deaths"] for m in matches)
        db.execute(
            "UPDATE players SET elo = ?, matches_played = ?, wins = ?, kills = ?, deaths = ? WHERE user_id = ?",
            (p["elo"], len(matches), wins, kills, deaths, user_id),
        )
        print(f"{p['nickname']}: ELO {p['elo']}, матчей {len(matches)}, побед {wins}, "
              f"K/D {kills}/{deaths} = {kills / max(deaths, 1):.2f}")
    db.commit()
    db.close()


if __name__ == "__main__":
    main()