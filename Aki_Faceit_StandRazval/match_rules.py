"""Единые правила счёта и смены сторон для обычных и турнирных матчей."""
from __future__ import annotations


def side_switch_after(mode_size: int) -> int | None:
    """Количество сыгранных раундов до смены сторон: 2v2 — 7, 4v4/5v5 — 9."""
    mode = int(mode_size)
    if mode == 2:
        return 7
    if mode in (4, 5):
        return 9
    return None


def round_target(mode_size: int) -> int | None:
    """До скольких победных раундов играется режим; None для нераундовых режимов."""
    mode = int(mode_size)
    if mode == 2:
        return 8
    if mode in (4, 5):
        return 10
    return None


def sides_swapped(mode_size: int, ct_score: int, t_score: int) -> bool:
    """Стороны меняются после 7/9 сыгранных раундов, перед следующим раундом."""
    threshold = side_switch_after(mode_size)
    if threshold is None:
        return False
    return int(ct_score) + int(t_score) > threshold


def side_score_to_team_score(
    mode_size: int,
    team1_start_side: str,
    ct_score: int,
    t_score: int,
    *,
    require_finished_score: bool = True,
) -> tuple[int, int, bool, str]:
    """Переводит финальный счёт на табло CT:T в счёт Команда 1:Команда 2.

    Одна и та же функция используется обычными и турнирными лобби.
    team1_start_side — сторона Команды 1 в начале карты; после порога она
    автоматически меняется. При require_finished_score победитель должен иметь
    ровно 8 раундов в 2v2 или 10 раундов в 4v4/5v5.
    """
    mode = int(mode_size)
    target = round_target(mode)
    if target is None:
        raise ValueError("Смена сторон применяется только к 2v2, 4v4 и 5v5.")
    side = str(team1_start_side or "").upper()
    if side not in ("CT", "T"):
        raise ValueError("Не удалось определить начальную сторону первой команды.")
    ct, terrorist = int(ct_score), int(t_score)
    if ct < 0 or terrorist < 0 or ct == terrorist:
        raise ValueError("Счёт CT:T должен быть неотрицательным и без ничьей.")

    swapped = sides_swapped(mode, ct, terrorist)
    final_side = ("T" if side == "CT" else "CT") if swapped else side
    score1, score2 = (ct, terrorist) if final_side == "CT" else (terrorist, ct)

    if require_finished_score and max(score1, score2) != target:
        raise ValueError(f"В этом режиме победитель должен иметь ровно {target} раундов.")
    if max(score1, score2) > target:
        raise ValueError(f"В этом режиме нельзя набрать больше {target} раундов.")
    return score1, score2, swapped, final_side
