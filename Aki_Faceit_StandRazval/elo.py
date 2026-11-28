from decimal import ROUND_HALF_UP, Decimal

START_ELO = 1000  # стартовое ELO нового игрока (поменяй, если нужно другое)
MIN_ELO = 100     # ниже 100 ELO не опускается

PREMIUM_GAIN_MULT = "1.25"      # премиум: +25% к начисляемому ELO (на потери не влияет)

# (уровень, верхняя граница ELO включительно). Уровень 10: 2001+
_LEVEL_LIMITS = [
    (1, 500),
    (2, 750),
    (3, 900),
    (4, 1050),
    (5, 1200),
    (6, 1350),
    (7, 1530),
    (8, 1750),
    (9, 2000),
]


def get_level(elo: int) -> int:
    for level, upper in _LEVEL_LIMITS:
        if elo <= upper:
            return level
    return 10


def calc_elo_change(
    won: bool,
    kills: int,
    deaths: int,
    rounds_won: int,
    rounds_lost: int,
    premium: bool = False,
) -> int:
    """Изменение ELO за матч. Итог округляется до целого по математическим правилам
    (0,5 и выше — в большую по модулю сторону).
    У премиум-игрока положительный итог дополнительно умножается на x1,25 (+25%)."""
    d = Decimal
    if won:
        total = d(25) + d("0.5") * kills - d(1) * deaths + d("0.3") * rounds_won - d(1) * rounds_lost
    else:
        total = d(-25) + d(1) * kills - d("0.5") * deaths + d(1) * rounds_won - d("0.3") * rounds_lost
    if premium and total > 0:
        total *= d(PREMIUM_GAIN_MULT)
    return int(total.quantize(d(1), rounding=ROUND_HALF_UP))


def apply_elo(current: int, change: int) -> int:
    return max(MIN_ELO, current + change)

def level_bounds(level: int) -> tuple[int, int | None]:
    """(нижняя граница, верхняя граница) ELO уровня. У 10-го уровня верхней границы нет."""
    lo = 0 if level <= 1 else _LEVEL_LIMITS[level - 2][1] + 1
    hi = _LEVEL_LIMITS[level - 1][1] if level <= len(_LEVEL_LIMITS) else None
    return lo, hi