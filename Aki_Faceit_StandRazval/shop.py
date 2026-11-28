"""Магазин: покупка Premium.

Оплата ручная: игрок выбирает товар, бот показывает цену и кнопку «написать админу».
После оплаты админ выдаёт Premium командой /givepremium <user_id> <дней>, а разбан / размут / снятие
предупреждения делает через админ-панель (кнопки «Разбанить», «Размутить», «Снять предупреждение»).

Услуги: разбан (100 ₽ / 75 ⭐), размут и снятие одного предупреждения (по 25 ₽ / 15 ⭐).

Что даёт Premium:
  • +25% к начисляемому ELO (см. elo.calc_elo_change(..., premium=True));
  • пати на 3 игрока вместо 2, если Premium у лидера (bot.py, PARTY_MAX_PREMIUM);
  • приоритет капитана и хоста матча (mapveto.py; включаются в настройках);
  • приоритет в поддержке (support.py);
  • плашка PREMIUM в профиле — её цвет подстраивается под тему профиля (profile_card.py);
  • смена темы профиля и своего баннера (settings.py).
"""
import os
import time
from pathlib import Path
from datetime import datetime

import aiosqlite
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv

import i18n
from i18n import t

PROJECT_DIR = Path(__file__).resolve().parent
load_dotenv(PROJECT_DIR / ".env")
DB_PATH = str(PROJECT_DIR / "players.db")
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))

# Кнопка оплаты открывает чат с админом. Ссылка tg://user?id=... часто отклоняется Telegram (BUTTON_USER_PRIVACY_RESTRICTED),
# поэтому используем обычную ссылку по юзернейму. Если юзернейм сменится — поправь ADMIN_USERNAME в .env.
ADMIN_USERNAME = os.getenv("ADMIN_USERNAME", "akkimaaaaa").lstrip("@")
PAY_LINK = f"https://t.me/{ADMIN_USERNAME}"

# Тарифы: цена в рублях или в звёздах Telegram.
PREMIUM_PLANS = {
    "30": {"days": 30, "title": "plan_30", "rub": 40, "stars": 25},   # title — ключ в i18n
    "90": {"days": 90, "title": "plan_90", "rub": 75, "stars": 50},
}

# Платные услуги по снятию наказаний: ключ совпадает с названием действия в админ-панели.
SERVICES = {
    "unban":  {"title": "svc_unban",  "icon": "🔓", "rub": 100, "stars": 75},
    "unmute": {"title": "svc_unmute", "icon": "🔊", "rub": 25,  "stars": 15},
    "unwarn": {"title": "svc_unwarn", "icon": "➖", "rub": 25,  "stars": 15},
}

router = Router()

i18n._T.update({
    "svc_unban": ("Разбан", "Unban"),
    "svc_unmute": ("Размут", "Unmute"),
    "svc_unwarn": ("Снятие предупреждения", "Remove a warning"),
    "shop_services": ("🛡 <b>Снятие наказаний</b>\nРазбан, размут и снятие предупреждения — кнопки ниже.",
                      "🛡 <b>Penalty removal</b>\nUnban, unmute and warning removal — buttons below."),
    "svc_none_unban": ("У тебя нет активного бана", "You have no active ban"),
    "svc_none_unmute": ("У тебя нет активного мута", "You have no active mute"),
    "svc_none_unwarn": ("У тебя нет предупреждений", "You have no warnings"),
    "svc_text": (
        "{icon} <b>{item}</b>\n\nСтоимость: <b>{rub} ₽</b> или <b>{stars} ⭐</b>\n\n"
        "Нажми кнопку ниже и напиши администратору, а в сообщении укажи свой ID: <code>{uid}</code>\n\n"
        "После оплаты наказание будет снято вручную.",
        "{icon} <b>{item}</b>\n\nPrice: <b>{rub} ₽</b> or <b>{stars} ⭐</b>\n\n"
        "Press the button below and message the administrator, including your ID: <code>{uid}</code>\n\n"
        "After payment, the penalty will be removed manually."),
})


# ---------------------------------------------------------------- база

async def init_shop_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("PRAGMA table_info(players)")
        cols = {row[1] for row in await cur.fetchall()}
        if "premium_until" not in cols:  # unix-время окончания Premium, 0 — нет
            await db.execute("ALTER TABLE players ADD COLUMN premium_until INTEGER NOT NULL DEFAULT 0")
        await db.execute(
            """CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                item TEXT NOT NULL,
                amount INTEGER NOT NULL,
                currency TEXT NOT NULL,
                charge_id TEXT NOT NULL UNIQUE,
                created_at INTEGER NOT NULL
            )"""
        )
        await db.commit()


async def get_premium_until(user_id: int) -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT premium_until FROM players WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
    return int(row[0]) if row else 0


async def is_premium(user_id: int) -> bool:
    return await get_premium_until(user_id) > time.time()


async def grant_premium(db: aiosqlite.Connection, user_id: int, days: int) -> int:
    """Продлевает Premium (если уже активен — добавляет дни к концу). Возвращает новое время окончания."""
    cur = await db.execute("SELECT premium_until FROM players WHERE user_id = ?", (user_id,))
    row = await cur.fetchone()
    base = max(int(time.time()), int(row[0]) if row else 0)
    until = base + days * 86400
    await db.execute("UPDATE players SET premium_until = ? WHERE user_id = ?", (until, user_id))
    return until


def fmt_date(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%d.%m.%Y")


def fmt_price(plan: dict) -> str:
    return f"{plan['rub']} ₽ / {plan['stars']} ⭐"


# ---------------------------------------------------------------- экран магазина

async def shop_text(user_id: int) -> str:
    lang = await i18n.get_lang(user_id)
    until = await get_premium_until(user_id)
    status = (
        t(lang, "prem_active", date=fmt_date(until))
        if until > time.time()
        else t(lang, "prem_inactive")
    )
    return (f"{t(lang, 'shop_title')}{t(lang, 'perks')}\n\n{status}\n\n{t(lang, 'shop_hint')}"
            f"\n\n{t(lang, 'shop_services')}")


def shop_kb(lang: str = "ru") -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(
            text=f"⭐ Premium · {t(lang, plan['title'])} — {fmt_price(plan)}",
            callback_data=f"shop:buy:{key}",
        )]
        for key, plan in PREMIUM_PLANS.items()
    ]
    rows += [
        [InlineKeyboardButton(
            text=f"{svc['icon']} {t(lang, svc['title'])} — {fmt_price(svc)}",
            callback_data=f"shop:svc:{key}",
        )]
        for key, svc in SERVICES.items()
    ]
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="play:back")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def player_exists(user_id: int) -> bool:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT 1 FROM players WHERE user_id = ?", (user_id,))
        return await cur.fetchone() is not None


@router.callback_query(F.data == "menu:shop")
async def open_shop(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    if not await player_exists(call.from_user.id):
        await call.answer(t(lang, "start_first"), show_alert=True)
        return
    await call.message.edit_text(await shop_text(call.from_user.id), reply_markup=shop_kb(lang))
    await call.answer()


@router.callback_query(F.data.regexp(r"^shop:buy:\w+$"))
async def shop_buy(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    key = call.data.split(":")[2]
    plan = PREMIUM_PLANS.get(key)
    if plan is None or not await player_exists(call.from_user.id):
        await call.answer(t(lang, "plan_unavailable"), show_alert=True)
        return
    text = t(lang, "buy_text", plan=t(lang, plan["title"]), rub=plan["rub"], stars=plan["stars"],
             uid=call.from_user.id)
    await _pay_screen(call, lang, text)


async def _pay_screen(call: CallbackQuery, lang: str, text: str) -> None:
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t(lang, "buy_btn"), url=PAY_LINK)],
        [InlineKeyboardButton(text=t(lang, "back"), callback_data="menu:shop")],
    ])
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        # Telegram не принял ссылку — показываем без кнопки
        await call.message.edit_text(
            text + t(lang, "buy_nobtn"),
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text=t(lang, "back"), callback_data="menu:shop")],
            ]),
        )
    await call.answer()


async def _penalties(user_id: int) -> dict[str, bool]:
    """Какие наказания сейчас действуют (читаем напрямую из БД, чтобы не импортировать admin.py)."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT ban_until,mute_until,warns,match_cooldown_until FROM players WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
    ban, mute, warns, cooldown = row if row else (0, 0, 0, 0)
    now = time.time()
    return {"unban": ban > now, "unmute": mute > now or cooldown > now, "unwarn": warns > 0}


@router.callback_query(F.data.regexp(r"^shop:svc:\w+$"))
async def shop_service(call: CallbackQuery):
    lang = await i18n.get_lang(call.from_user.id)
    key = call.data.split(":")[2]
    svc = SERVICES.get(key)
    if svc is None or not await player_exists(call.from_user.id):
        await call.answer(t(lang, "plan_unavailable"), show_alert=True)
        return
    if not (await _penalties(call.from_user.id))[key]:
        await call.answer(t(lang, f"svc_none_{key}"), show_alert=True)
        return
    text = t(lang, "svc_text", icon=svc["icon"], item=t(lang, svc["title"]), rub=svc["rub"],
             stars=svc["stars"], uid=call.from_user.id)
    await _pay_screen(call, lang, text)


# ---------------------------------------------------------------- админ: выдать Premium

@router.message(Command("givepremium"), F.from_user.id == ADMIN_ID)
async def give_premium(message: Message):
    """/givepremium <user_id> <дней> — выдать после оплаты (дни можно отрицательные — убрать срок)."""
    parts = (message.text or "").split()
    if len(parts) != 3 or not parts[1].lstrip("-").isdigit() or not parts[2].lstrip("-").isdigit():
        await message.answer("Использование: <code>/givepremium user_id дней</code>")
        return
    target, days = int(parts[1]), int(parts[2])
    if not await player_exists(target):
        await message.answer("Игрок с таким user_id не найден.")
        return
    async with aiosqlite.connect(DB_PATH) as db:
        until = await grant_premium(db, target, days)
        await db.commit()
    await message.answer(f"✅ Premium для {target} до {fmt_date(until)}.")