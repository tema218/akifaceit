"""Поддержка: обращения пользователей с вложениями, ответами администратора и отзывом."""
import contextlib
import html
import os
import re
import time
from datetime import datetime

import aiosqlite
from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaDocument,
                           InputMediaPhoto, InputMediaVideo, Message)
from dotenv import load_dotenv
import admin
import cleanup
import i18n
from i18n import t
from shop import DB_PATH, is_premium

load_dotenv()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
router = Router()
MAX_FILES = 5
MIN_DESCRIPTION = 20
MAX_DESCRIPTION = 1500
TICKETS_PER_PAGE = 8


# bot.py подставляет сюда show_main_menu(message, user_id)
open_main_menu = None


# bot.py подставляет: поддержку можно открыть прямо из матча, и тогда «Назад» ведёт обратно на экран матча
in_match = None          # (user_id) -> bool: игрок сейчас в найденном матче
set_away = None          # (user_id, away: bool): пометить, что игрок в поддержке (экран матча не перерисовывается)
return_to_match = None   # async (message, user_id) -> bool: показать экран матча; False — матча уже нет


async def go_main_menu(message: Message, user_id: int, edit: bool = False) -> None:
    if open_main_menu is not None:
        await open_main_menu(message, user_id, edit=edit)


class SupportFlow(StatesGroup):
    description = State()
    attachments = State()
    admin_reply = State()
    user_reply = State()


def _tr(lang, prefix, value):
    """Перевод значения, которое в базе хранится по-русски (статус, причина). Нет перевода — как есть."""
    key = prefix + str(value)
    res = t(lang, key)
    return str(value) if res == key else res


def main_support_kb(lang="ru"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t(lang, "sp_new_b"), callback_data="support:new")],
        [InlineKeyboardButton(text=t(lang, "sp_list_b"), callback_data="support:list")],
        [InlineKeyboardButton(text=t(lang, "back"), callback_data="support:back")],
    ])


def description_kb(lang="ru"):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t(lang, "back"), callback_data="support:menu")],
    ])


def attachments_kb(has_files=False, lang="ru"):
    rows = [[InlineKeyboardButton(text=t(lang, "sp_done_b"), callback_data="support:done")]]
    if has_files:
        rows.append([InlineKeyboardButton(text=t(lang, "sp_clear_b"), callback_data="support:clearfiles")])
    rows.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="support:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)




def reason_kb():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Техническая проблема", callback_data="support:reason:Техническая проблема")],
        [InlineKeyboardButton(text="Проблема с аккаунтом", callback_data="support:reason:Проблема с аккаунтом")],
        [InlineKeyboardButton(text="Оплата / Premium", callback_data="support:reason:Оплата / Premium")],
        [InlineKeyboardButton(text="Другое", callback_data="support:reason:Другое")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="support:back")],
    ])


def request_actions(request_id, status, is_admin=False, lang="ru"):
    rows = []
    if status in ("Новый", "В работе"):
        if is_admin:
            rows.append([
                InlineKeyboardButton(text="💬 Ответить", callback_data=f"support:reply:{request_id}"),
                InlineKeyboardButton(text="✅ Закрыть", callback_data=f"support:resolve:{request_id}"),
            ])
        else:
            rows.append([InlineKeyboardButton(text=t(lang, "sp_ureply_b"), callback_data=f"support:ureply:{request_id}")])
            rows.append([InlineKeyboardButton(text=t(lang, "sp_revoke_b"), callback_data=f"support:revoke:{request_id}")])
    if is_admin:
        rows.append([InlineKeyboardButton(text="📨 К обращениям", callback_data="support:alist:0")])
    else:
        rows.append([InlineKeyboardButton(text=t(lang, "sp_to_list_b"), callback_data="support:list")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def init_support_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""CREATE TABLE IF NOT EXISTS support_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            description TEXT NOT NULL,
            reason TEXT NOT NULL DEFAULT 'Другое',
            status TEXT NOT NULL DEFAULT 'Новый',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS support_files (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL,
            file_id TEXT NOT NULL,
            file_type TEXT NOT NULL,
            FOREIGN KEY(request_id) REFERENCES support_requests(id)
        )""")
        await db.execute("""CREATE TABLE IF NOT EXISTS support_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            request_id INTEGER NOT NULL,
            sender_id INTEGER NOT NULL,
            text TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        await db.commit()


async def _get_request(request_id):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id,user_id,description,reason,status,created_at,updated_at "
            "FROM support_requests WHERE id=?", (request_id,))
        row = await cur.fetchone()
        if not row:
            return None
        cur = await db.execute(
            "SELECT file_id,file_type FROM support_files WHERE request_id=? ORDER BY id",
            (request_id,))
        files = await cur.fetchall()
    return row, files


async def _set_status(request_id, status):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE support_requests SET status=?, updated_at=? WHERE id=?",
                         (status, int(time.time()), request_id))
        await db.commit()


CAPTION_LIMIT = 1024          # лимит подписи к медиа в Telegram
_TAG = re.compile(r"<(/?)([a-z-]+)[^>]*>")


def _fit_caption(text, limit=CAPTION_LIMIT - 60):
    """Текст -> подпись к файлу. Если не влезает — режем аккуратно (не посреди тега) и закрываем теги.
    Возвращает (подпись, был_ли_обрезан)."""
    if len(text) <= CAPTION_LIMIT:
        return text, False
    cut = text[:limit]
    lt = cut.rfind("<")
    if lt > cut.rfind(">"):
        cut = cut[:lt]
    amp = cut.rfind("&")
    if amp != -1 and ";" not in cut[amp:]:
        cut = cut[:amp]
    stack = []
    for m in _TAG.finditer(cut):
        if not m.group(1):
            stack.append(m.group(2))
        elif stack and stack[-1] == m.group(2):
            stack.pop()
    return cut.rstrip() + "…" + "".join(f"</{tag}>" for tag in reversed(stack)), True


def _input_media(file_id, file_type, caption=None):
    cls = {"photo": InputMediaPhoto, "video": InputMediaVideo}.get(file_type, InputMediaDocument)
    return cls(media=file_id, caption=caption) if caption else cls(media=file_id)


async def _send_batch(bot, chat_id, items, caption, kb, silent):
    if len(items) == 1:
        file_id, file_type = items[0]
        send, arg = {"photo": (bot.send_photo, "photo"), "video": (bot.send_video, "video")}.get(
            file_type, (bot.send_document, "document"))
        await send(chat_id, **{arg: file_id}, caption=caption, reply_markup=kb, disable_notification=silent)
    else:
        media = [_input_media(fid, ft, caption if i == 0 else None) for i, (fid, ft) in enumerate(items)]
        await bot.send_media_group(chat_id, media, disable_notification=silent)


async def _send_ticket(bot, chat_id, text, kb, files, stub="⬆️", keep=False, silent=False):
    """Обращение вместе с вложениями: текст — подпись к первому файлу, кнопки — на нём же (если файл один).
    Альбом и подпись длиннее 1024 символов Telegram не умеет сочетать с кнопками, поэтому тогда
    кнопки (и полный текст, если он обрезан) идут отдельным сообщением сразу под файлами.
    keep=True — сообщения остаются в чате (уведомления админам), иначе уходят вместе с «окном»."""
    items = list(files)[:MAX_FILES]
    visual = [i for i in items if i[1] in ("photo", "video")]
    docs = [i for i in items if i[1] not in ("photo", "video")]      # документы в один альбом с фото нельзя
    batches = [b for b in (visual, docs) if b]
    caption, truncated = _fit_caption(text)
    inline = len(batches) == 1 and len(batches[0]) == 1 and not truncated
    try:
        for n, batch in enumerate(batches):
            ctx = cleanup.ignore() if keep else (cleanup.attach() if n else contextlib.nullcontext())
            with ctx:
                await _send_batch(bot, chat_id, batch, caption if n == 0 else None, kb if inline else None, silent)
        if not inline:
            with (cleanup.ignore() if keep else cleanup.attach()):
                await bot.send_message(chat_id, text if truncated else stub, reply_markup=kb,
                                       disable_notification=silent)
    except TelegramForbiddenError:
        raise
    except Exception:       # битый file_id и т.п. — хотя бы текст с кнопками
        with (cleanup.ignore() if keep else contextlib.nullcontext()):
            await bot.send_message(chat_id, text, reply_markup=kb, disable_notification=silent)


async def _show_text(call, text, kb):
    """Показать экран на месте нажатой кнопки. Если там фото/файл (в текст не отредактировать) — новым сообщением."""
    if call.message.text is not None:
        with contextlib.suppress(TelegramBadRequest):
            await call.message.edit_text(text, reply_markup=kb)
    else:
        await call.message.answer(text, reply_markup=kb)


def notify_kb(request_id):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="🏠 В меню", callback_data="support:back"),
        InlineKeyboardButton(text="👁 Рассмотреть", callback_data=f"support:view:{request_id}"),
    ]])


async def _notify_admins(bot, text, premium=False, request_id=None):
    """Короткое уведомление всем админам (со звуком, у Premium — с пометкой ⭐). Не трогает «окно» меню админа."""
    for aid in admin.admin_ids():
        try:
            with cleanup.ignore():
                await bot.send_message(aid, text, reply_markup=notify_kb(request_id) if request_id else None)
        except Exception:
            pass  # админ не запускал бота / заблокировал — остальным всё равно отправляем


async def _who(user_id):
    prow = await admin.player_row(user_id)
    return html.escape(prow[0]) if prow else f"<code>{user_id}</code>"


async def _notify_admin(bot, request_id):
    data = await _get_request(request_id)
    if not data:
        return
    user_id = data[0][1]
    if not await is_premium(user_id):
        return      # уведомления — только о Premium-игроках; остальные тикеты видны в «Обращениях»
    text = f"⭐ <b>Premium</b> · <b>{await _who(user_id)}</b> отправил тикет <b>#{request_id}</b>"
    await _notify_admins(bot, text, premium=True, request_id=request_id)


async def _thread_text(rid, owner_id, lang):
    """Переписка по обращению (последние сообщения, чтобы влезть в лимит Telegram)."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT sender_id,text,created_at FROM support_messages WHERE request_id=? ORDER BY id", (rid,))
        msgs = await cur.fetchall()
    blocks, total = [], 0
    for sender, text, ts in reversed(msgs):
        who = t(lang, "sp_who_user" if sender == owner_id else "sp_who_staff")
        block = f"{who} · {datetime.fromtimestamp(ts).strftime('%d.%m %H:%M')}\n{html.escape(text)}"
        if blocks and total + len(block) > 1800:
            break
        blocks.append(block)
        total += len(block)
    if not blocks:
        return ""
    return "\n\n" + t(lang, "sp_thread") + "\n\n" + "\n\n".join(reversed(blocks))


async def _open_tickets():
    """Открытые обращения: сначала Premium-игроки (по текущему статусу), внутри — новые, затем старые по времени."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT r.id, r.status, p.nickname, (COALESCE(p.premium_until, 0) > ?) AS prem "
            "FROM support_requests r LEFT JOIN players p ON p.user_id = r.user_id "
            "WHERE r.status IN ('Новый','В работе') "
            "ORDER BY prem DESC, (r.status = 'Новый') DESC, r.id ASC",
            (int(time.time()),))
        return await cur.fetchall()


async def tickets_view(page=0):
    """Текст и клавиатура списка открытых обращений для админа."""
    rows = await _open_tickets()
    pages = max(1, -(-len(rows) // TICKETS_PER_PAGE))
    page = min(max(page, 0), pages - 1)
    chunk = rows[page * TICKETS_PER_PAGE:(page + 1) * TICKETS_PER_PAGE]
    prem_n = sum(1 for r in rows if r[3])
    text = (f"📨 <b>Открытые обращения</b>\nВсего: {len(rows)} · ⭐ Premium: {prem_n}\n"
            "⭐ — Premium-игроки, они всегда вверху очереди.")
    if not rows:
        text += "\n\nОткрытых обращений нет."
    buttons = [[InlineKeyboardButton(
        text=f"{'⭐' if prem else '▫️'} #{rid} {_status_icon(st)} {(nick or '—')[:20]}",
        callback_data=f"support:view:{rid}")] for rid, st, nick, prem in chunk]
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀️", callback_data=f"support:alist:{page - 1}"))
        nav.append(InlineKeyboardButton(text=f"{page + 1}/{pages}", callback_data=f"support:alist:{page}"))
        if page < pages - 1:
            nav.append(InlineKeyboardButton(text="▶️", callback_data=f"support:alist:{page + 1}"))
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="⬅️ В панель", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


def _status_icon(status):
    return {"Новый": "🆕", "В работе": "🟡", "Решён": "✅", "Отозван": "🚫"}.get(status, "📨")


@router.callback_query(F.data == "menu:support")
@router.callback_query(F.data == "support:menu")
async def open_support(call: CallbackQuery, state: FSMContext):
    await state.clear()
    if in_match is not None and in_match(call.from_user.id):
        set_away(call.from_user.id, True)
    await cleanup.sweep(call.bot, call.message.chat.id, keep=call.message.message_id)
    lang = await i18n.get_lang(call.from_user.id)
    await _show_text(call, t(lang, "sp_title"), main_support_kb(lang))
    await call.answer()


@router.callback_query(F.data == "support:new")
async def start_request(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(SupportFlow.description)
    lang = await i18n.get_lang(call.from_user.id)
    await call.message.edit_text(t(lang, "sp_prompt"), reply_markup=description_kb(lang))
    await call.answer()


@router.message(SupportFlow.description, F.text, ~F.text.startswith("/"))
async def receive_description(message: Message, state: FSMContext):
    description = message.text.strip()
    lang = await i18n.get_lang(message.from_user.id)
    if not MIN_DESCRIPTION <= len(description) <= MAX_DESCRIPTION:
        await cleanup.temp_reply(message, t(lang, "sp_desc_bad"))
        return
    await state.update_data(description=description, files=[])
    await state.set_state(SupportFlow.attachments)
    await message.answer(t(lang, "sp_attach"), reply_markup=attachments_kb(lang=lang))


@router.callback_query(SupportFlow.attachments, F.data == "support:clearfiles")
async def clear_files(call: CallbackQuery, state: FSMContext):
    await state.update_data(files=[])
    lang = await i18n.get_lang(call.from_user.id)
    await call.message.edit_text(t(lang, "sp_files_removed"), reply_markup=attachments_kb(lang=lang))
    await call.answer()


@router.message(SupportFlow.attachments, F.photo | F.video | F.document)
async def add_attachment(message: Message, state: FSMContext):
    data = await state.get_data()
    files = data.get("files", [])
    lang = await i18n.get_lang(message.from_user.id)
    if len(files) >= MAX_FILES:
        await cleanup.temp_reply(message, t(lang, "sp_too_many"))
        return
    if message.photo:
        item = {"file_id": message.photo[-1].file_id, "file_type": "photo"}
    elif message.video:
        item = {"file_id": message.video.file_id, "file_type": "video"}
    else:
        item = {"file_id": message.document.file_id, "file_type": "document"}
    files.append(item)
    await state.update_data(files=files)
    await message.answer(t(lang, "sp_file_added", n=len(files), max=MAX_FILES),
                         reply_markup=attachments_kb(bool(files), lang))


@router.message(SupportFlow.attachments)
async def attachments_wrong_input(message: Message):
    await cleanup.temp_reply(message, t(await i18n.get_lang(message.from_user.id), "sp_wrong_input"))


@router.callback_query(SupportFlow.attachments, F.data == "support:done")
async def attachments_done(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = await i18n.get_lang(call.from_user.id)
    if not data.get("description"):
        await call.answer(t(lang, "sp_fill_first"), show_alert=True)
        return
    await state.update_data(reason="Другое")
    files = data.get("files", [])
    preview = t(lang, "sp_preview", desc=html.escape(data["description"]), n=len(files))
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=t(lang, "sp_edit_b"), callback_data="support:edit"),
            InlineKeyboardButton(text=t(lang, "sp_send_b"), callback_data="support:send"),
        ],
        [InlineKeyboardButton(text=t(lang, "back"), callback_data="support:menu")],
    ])
    await call.message.edit_text(preview, reply_markup=kb)
    await call.answer()


@router.callback_query(F.data == "support:edit")
async def edit_request(call: CallbackQuery, state: FSMContext):
    await state.set_state(SupportFlow.description)
    lang = await i18n.get_lang(call.from_user.id)
    await call.message.edit_text(t(lang, "sp_edit_prompt"), reply_markup=description_kb(lang))
    await call.answer()


@router.callback_query(F.data == "support:send")
async def submit_request(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    lang = await i18n.get_lang(call.from_user.id)
    if not data.get("description"):
        await call.answer(t(lang, "sp_fill_first"), show_alert=True)
        return
    now = int(time.time())
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "INSERT INTO support_requests(user_id,description,reason,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?)",
            (call.from_user.id, data["description"], data.get("reason", "Другое"), "Новый", now, now))
        rid = cur.lastrowid
        for f in data.get("files", [])[:MAX_FILES]:
            await db.execute(
                "INSERT INTO support_files(request_id,file_id,file_type) VALUES(?,?,?)",
                (rid, f["file_id"], f["file_type"]))
        await db.commit()
    await state.clear()
    await call.message.edit_text(
        t(lang, "sp_sent", rid=rid) + t(lang, "sp_title"),
        reply_markup=main_support_kb(lang),
    )
    await _notify_admin(call.bot, rid)
    await call.answer(t(lang, "sp_sent_toast"))


@router.callback_query(F.data == "support:list")
async def support_list(call: CallbackQuery):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT id,reason,status FROM support_requests WHERE user_id=? ORDER BY id DESC LIMIT 10",
            (call.from_user.id,))
        rows = await cur.fetchall()
    lang = await i18n.get_lang(call.from_user.id)
    buttons = [[InlineKeyboardButton(text=t(lang, "sp_item", icon=_status_icon(s), rid=rid, status=_tr(lang, "st_", s)),
                                     callback_data=f"support:view:{rid}")]
               for rid, reason, s in rows]
    buttons.append([InlineKeyboardButton(text=t(lang, "back"), callback_data="support:menu")])
    title = t(lang, "sp_my") + ("" if rows else t(lang, "sp_none"))
    await cleanup.sweep(call.bot, call.message.chat.id, keep=call.message.message_id)
    await _show_text(call, title, InlineKeyboardMarkup(inline_keyboard=buttons))
    await call.answer()


@router.callback_query(F.data.regexp(r"^support:alist:\d+$"))
async def admin_tickets(call: CallbackQuery, state: FSMContext):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Только для администраторов.", show_alert=True)
        return
    await state.clear()
    text, kb = await tickets_view(int(call.data.rsplit(":", 1)[1]))
    await cleanup.sweep(call.bot, call.message.chat.id, keep=call.message.message_id)
    await _show_text(call, text, kb)
    await call.answer()


@router.callback_query(F.data.startswith("support:view:"))
async def view_request(call: CallbackQuery):
    rid = int(call.data.rsplit(":", 1)[1])
    data = await _get_request(rid)
    lang = await i18n.get_lang(call.from_user.id)
    is_adm = admin.is_admin(call.from_user.id)
    if not data or (data[0][1] != call.from_user.id and not is_adm):
        await call.answer(t(lang, "sp_not_found"), show_alert=True)
        return
    row, files = data
    _, uid, desc, reason, status, created, updated = row
    text = t(lang, "sp_view", rid=rid, reason=html.escape(_tr(lang, "rs_", reason)),
             status=html.escape(_tr(lang, "st_", status)), desc=html.escape(desc))
    text += await _thread_text(rid, uid, lang)
    if is_adm:
        prow = await admin.player_row(uid)
        text = ("⭐ <b>PREMIUM</b>\n" if await is_premium(uid) else "") + text
        text += f"\nИгрок: {html.escape(prow[0]) + ' · ' if prow else ''}<code>{uid}</code>"
    kb = request_actions(rid, status, is_admin=is_adm, lang=lang)
    if files:
        # текст обращения становится подписью к вложениям; прежнее «окно» удалится автоматически
        await _send_ticket(call.bot, call.message.chat.id, text, kb, files, stub=t(lang, "sp_stub", rid=rid))
    else:
        await cleanup.sweep(call.bot, call.message.chat.id, keep=call.message.message_id)
        await _show_text(call, text, kb)
    await call.answer()


@router.callback_query(F.data == "support:back")
async def support_back(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await cleanup.sweep(call.bot, call.message.chat.id, keep=call.message.message_id)
    await call.answer()
    # матч ещё идёт — «Назад» возвращает на экран матча; матч уже отменён/завершён — в главное меню
    if return_to_match is not None and await return_to_match(call.message, call.from_user.id):
        return
    await go_main_menu(call.message, call.from_user.id, edit=call.message.text is not None)


@router.callback_query(F.data.startswith("support:revoke:"))
async def revoke_request(call: CallbackQuery):
    rid = int(call.data.rsplit(":", 1)[1])
    data = await _get_request(rid)
    lang = await i18n.get_lang(call.from_user.id)
    if not data or data[0][1] != call.from_user.id:
        await call.answer(t(lang, "sp_not_found"), show_alert=True)
        return
    if data[0][4] not in ("Новый", "В работе"):
        await call.answer(t(lang, "sp_closed"), show_alert=True)
        return
    await _set_status(rid, "Отозван")
    await _show_text(call, t(lang, "sp_revoked", rid=rid), InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t(lang, "sp_to_list_b"), callback_data="support:list")]]))
    if await is_premium(call.from_user.id):
        await _notify_admins(call.bot, f"🚫 Premium-игрок отозвал обращение <b>#{rid}</b>.")
    await call.answer(t(lang, "sp_revoked_toast"))


@router.callback_query(F.data.startswith("support:reply:"))
async def begin_reply(call: CallbackQuery, state: FSMContext):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Эта кнопка доступна только администратору.", show_alert=True)
        return
    rid = int(call.data.rsplit(":", 1)[1])
    data = await _get_request(rid)
    if not data:
        await call.answer("Запрос не найден.", show_alert=True)
        return
    await state.clear()
    await state.set_state(SupportFlow.admin_reply)
    await state.update_data(reply_request_id=rid)
    with cleanup.attach():      # обращение с вложениями остаётся на экране, пока пишешь ответ
        await call.message.answer(f"Напиши ответ для обращения #{rid}. Для отмены отправь /cancel.")
    await call.answer()


@router.callback_query(F.data.startswith("support:resolve:"))
async def resolve_request(call: CallbackQuery):
    if not admin.is_admin(call.from_user.id):
        await call.answer("Эта кнопка доступна только администратору.", show_alert=True)
        return
    rid = int(call.data.rsplit(":", 1)[1])
    data = await _get_request(rid)
    if not data:
        await call.answer("Запрос не найден.", show_alert=True)
        return
    if data[0][4] not in ("Новый", "В работе"):
        await call.answer("Обращение уже закрыто.", show_alert=True)
        return
    await _set_status(rid, "Решён")
    user_id = data[0][1]
    with contextlib.suppress(Exception):
        with cleanup.ignore():
            await call.bot.send_message(
                user_id, t(await i18n.get_lang(user_id), "sp_resolved_msg", rid=rid))
    await _show_text(
        call, f"✅ Обращение <b>#{rid}</b> закрыто.",
        InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📨 К обращениям", callback_data="support:alist:0")]]))
    await call.answer()


@router.callback_query(F.data.startswith("support:ureply:"))
async def begin_user_reply(call: CallbackQuery, state: FSMContext):
    rid = int(call.data.rsplit(":", 1)[1])
    data = await _get_request(rid)
    lang = await i18n.get_lang(call.from_user.id)
    if not data or data[0][1] != call.from_user.id:
        await call.answer(t(lang, "sp_not_found"), show_alert=True)
        return
    if data[0][4] not in ("Новый", "В работе"):
        await call.answer(t(lang, "sp_closed"), show_alert=True)
        return
    await state.clear()
    await state.set_state(SupportFlow.user_reply)
    await state.update_data(user_reply_id=rid)
    await call.message.answer(
        t(lang, "sp_ureply_prompt", rid=rid),
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text=t(lang, "back"), callback_data=f"support:view:{rid}")]]))
    await call.answer()


@router.message(SupportFlow.user_reply, F.text, ~F.text.startswith("/"))
async def send_user_reply(message: Message, state: FSMContext):
    data = await state.get_data()
    rid = data.get("user_reply_id")
    request = await _get_request(rid) if rid else None
    lang = await i18n.get_lang(message.from_user.id)
    if not request or request[0][1] != message.from_user.id:
        await state.clear()
        await cleanup.temp_reply(message, t(lang, "sp_not_found"))
        return
    if request[0][4] not in ("Новый", "В работе"):
        await state.clear()
        await cleanup.temp_reply(message, t(lang, "sp_closed"))
        return
    text = message.text.strip()
    if not 1 <= len(text) <= MAX_DESCRIPTION:
        await cleanup.temp_reply(message, t(lang, "sp_ureply_bad", max=MAX_DESCRIPTION))
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO support_messages(request_id,sender_id,text,created_at) VALUES(?,?,?,?)",
                         (rid, message.from_user.id, text, int(time.time())))
        await db.commit()
    await _set_status(rid, "Новый")      # снова ждёт ответа поддержки
    await state.clear()
    if await is_premium(message.from_user.id):      # уведомляем только о Premium-игроках
        await _notify_admins(
            message.bot,
            f"⭐ <b>Premium</b> · <b>{await _who(message.from_user.id)}</b> ответил в тикете <b>#{rid}</b>",
            premium=True, request_id=rid)
    await message.answer(t(lang, "sp_ureply_sent", rid=rid), reply_markup=request_actions(rid, "Новый", lang=lang))


@router.message(SupportFlow.admin_reply, Command("cancel"))
async def cancel_reply(message: Message, state: FSMContext):
    await state.clear()
    await cleanup.temp_reply(message, "Ответ отменён.")


@router.message(SupportFlow.admin_reply, F.text, ~F.text.startswith("/"), F.from_user.id.func(admin.is_admin))
async def send_reply(message: Message, state: FSMContext):
    data = await state.get_data()
    rid = data.get("reply_request_id")
    request = await _get_request(rid) if rid else None
    if not request:
        await state.clear()
        await message.answer("Обращение не найдено.")
        return
    row, _ = request
    user_id = row[1]
    if row[4] not in ("Новый", "В работе"):
        await state.clear()
        await cleanup.temp_reply(message, "Обращение уже закрыто.")
        return
    answer = message.text.strip()
    if not answer:
        await message.answer("Ответ не должен быть пустым.")
        return
    try:
        with cleanup.ignore():
            await message.bot.send_message(
                user_id, t(lang_u := await i18n.get_lang(user_id), "sp_reply_msg", rid=rid, text=html.escape(answer)),
                reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                    text=t(lang_u, "sp_ureply_b"), callback_data=f"support:ureply:{rid}")]]))
    except TelegramForbiddenError:
        await message.answer("Не удалось отправить ответ: пользователь заблокировал бота.")
        await state.clear()
        return
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT INTO support_messages(request_id,sender_id,text,created_at) VALUES(?,?,?,?)",
                         (rid, message.from_user.id, answer, int(time.time())))
        await db.commit()
    await _set_status(rid, "В работе")
    await state.clear()
    await message.answer(f"✅ Ответ на обращение <b>#{rid}</b> отправлен. Когда вопрос решён — нажми «Закрыть».",
                         reply_markup=request_actions(rid, "В работе", is_admin=True))


@router.message(Command("support"))
async def support_command(message: Message):
    if not admin.is_admin(message.from_user.id):
        return
    text, kb = await tickets_view(0)
    await message.answer(text, reply_markup=kb)


@router.message(StateFilter(None), F.text.in_({"⬅️ Назад", "Отправить запрос", "Мои запросы"}))
async def legacy_reply_keyboard(message: Message, state: FSMContext):
    """Остатки старой нижней клавиатуры поддержки: убираем её и возвращаем в главное меню."""
    await state.clear()
    await go_main_menu(message, message.from_user.id)


i18n._T["sp_resolved_msg"] = (
    "✅ Обращение <b>#{rid}</b> закрыто. Если вопрос остался — создай новое в разделе «Поддержка».",
    "✅ Request <b>#{rid}</b> was closed. If you still need help, create a new one in “Support”.")

i18n._T.update({
    "sp_ureply_b": ("💬 Ответить", "💬 Reply"),
    "sp_ureply_prompt": ("Напиши сообщение для поддержки по обращению <b>#{rid}</b>.",
                         "Write your message to support for request <b>#{rid}</b>."),
    "sp_ureply_bad": ("Сообщение должно быть непустым и не длиннее {max} символов.",
                      "The message must not be empty or longer than {max} characters."),
    "sp_ureply_sent": ("✅ Сообщение отправлено в поддержку по обращению <b>#{rid}</b>.",
                       "✅ Your message was sent to support (request <b>#{rid}</b>)."),
    "sp_thread": ("<b>Переписка</b>", "<b>Conversation</b>"),
    "sp_who_user": ("👤 Игрок", "👤 Player"),
    "sp_who_staff": ("🛡 Поддержка", "🛡 Support"),
})

i18n._T["sp_stub"] = ("⬆️ Обращение <b>#{rid}</b>", "⬆️ Request <b>#{rid}</b>")