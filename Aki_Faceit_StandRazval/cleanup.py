"""Автоочистка чата: у игрока остаётся только последнее его сообщение и последнее сообщение бота.

Как это работает
  • Любое новое сообщение бота (send_message / send_photo / send_sticker / ...) автоматически
    удаляет предыдущие сообщения бота в этом чате — «окно» меняется на новое.
  • Когда игрок присылает новое сообщение, его предыдущее сообщение удаляется.
  • Временные уведомления (send_temp / temp_reply) живут 5 секунд и сами исчезают,
    при этом ничего не удаляют и не заменяют.
  • attach() — сообщение «прикрепляется» к текущему окну (вложения поддержки, стикер перед
    приветствием): оно не удаляет предыдущее и уйдёт вместе с окном.
  • ignore() — сообщение вообще не отслеживается (остаётся в чате навсегда).
  • keep_user_message(message) — сообщение игрока (например, присланный баннер) не удаляется
    следующим его сообщением и остаётся в чате навсегда.

Подключение (см. main() в bot.py):
    bot.session.middleware(cleanup.CleanupRequestMiddleware())
    dp.message.outer_middleware(cleanup.UserMessageCleanup())
    dp.callback_query.outer_middleware(cleanup.CallbackSeed())
"""
import asyncio
import contextlib
import logging
from contextvars import ContextVar

from aiogram import BaseMiddleware, Bot
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.methods import SendDocument, SendMediaGroup, SendMessage, SendPhoto, SendSticker, SendVideo
from aiogram.types import Message, ReplyKeyboardRemove

TEMP_SECONDS = 5

_TRACKED_METHODS = (SendMessage, SendPhoto, SendSticker, SendVideo, SendDocument, SendMediaGroup)

# режим отправки внутри текущей задачи: track | attach | ignore
_mode: ContextVar[str] = ContextVar("cleanup_mode", default="track")

_bot_msgs: dict[int, list[int]] = {}   # chat_id -> id сообщений бота, которые сейчас «на экране»
_user_msgs: dict[int, int] = {}        # chat_id -> id последнего сообщения игрока
_tasks: set[asyncio.Task] = set()      # чтобы фоновые задачи не собирал GC
_keep_user: set[tuple[int, int]] = set()  # (chat_id, message_id) сообщений игрока, которые не удаляем


def keep_user_message(message: Message) -> None:
    """Оставить это сообщение игрока в чате: автоочистка его не тронет."""
    _keep_user.add((message.chat.id, message.message_id))


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _delete_many(bot: Bot, chat_id: int, ids: list[int]) -> None:
    for mid in ids:
        try:
            await bot.delete_message(chat_id, mid)
        except TelegramAPIError:
            pass  # уже удалено / старше 48 часов
        except Exception:
            logging.exception("cleanup: не удалось удалить сообщение")


async def _delete_after(bot: Bot, chat_id: int, message_id: int, seconds: float) -> None:
    await asyncio.sleep(seconds)
    await _delete_many(bot, chat_id, [message_id])


@contextlib.contextmanager
def _use(mode: str):
    token = _mode.set(mode)
    try:
        yield
    finally:
        _mode.reset(token)


def attach():
    """Сообщения внутри блока добавляются к текущему окну и не удаляют его."""
    return _use("attach")


def ignore():
    """Сообщения внутри блока не отслеживаются и не удаляются автоматически."""
    return _use("ignore")


class CleanupRequestMiddleware(BaseRequestMiddleware):
    """Следит за всеми отправками бота и убирает предыдущее окно."""

    async def __call__(self, make_request, bot, method):
        result = await make_request(bot, method)
        mode = _mode.get()
        if mode != "ignore" and isinstance(method, _TRACKED_METHODS):
            sent = result if isinstance(result, list) else [result]      # альбом приходит списком сообщений
            sent = [m for m in sent if isinstance(m, Message)]
            if sent:
                chat_id = sent[0].chat.id
                ids = [m.message_id for m in sent]
                group = _bot_msgs.get(chat_id)
                if mode == "attach" and group:
                    group.extend(ids)
                else:
                    old = list(group or [])
                    _bot_msgs[chat_id] = ids
                    if old:
                        _spawn(_delete_many(bot, chat_id, old))
        return result


class UserMessageCleanup(BaseMiddleware):
    """После обработки сообщения игрока удаляет его предыдущее сообщение."""

    async def __call__(self, handler, event: Message, data):
        try:
            return await handler(event, data)
        finally:
            if event.chat.type == "private":
                prev = _user_msgs.get(event.chat.id)
                if (event.text or "").startswith("/start"):
                    # сама команда /start в чате не нужна — убираем её и предыдущее сообщение игрока
                    _user_msgs.pop(event.chat.id, None)
                    ids = [i for i in (prev, event.message_id) if i]
                    _spawn(_delete_many(event.bot, event.chat.id, ids))
                elif (event.chat.id, event.message_id) in _keep_user:
                    # сообщение помечено «оставить»: предыдущее убираем, а это больше не отслеживаем
                    _keep_user.discard((event.chat.id, event.message_id))
                    _user_msgs.pop(event.chat.id, None)
                    if prev and prev != event.message_id:
                        _spawn(_delete_many(event.bot, event.chat.id, [prev]))
                else:
                    _user_msgs[event.chat.id] = event.message_id
                    if prev and prev != event.message_id:
                        _spawn(_delete_many(event.bot, event.chat.id, [prev]))


class CallbackSeed(BaseMiddleware):
    """Если бот перезапускался, считаем сообщение, на кнопку которого нажали, текущим окном."""

    async def __call__(self, handler, event, data):
        m = event.message
        if m is not None and m.chat.id not in _bot_msgs:
            _bot_msgs[m.chat.id] = [m.message_id]
        return await handler(event, data)


async def sweep(bot: Bot, chat_id: int, keep: int) -> None:
    """Удаляет всё, что прикреплено к окну (файлы и т.п.), кроме сообщения keep."""
    group = _bot_msgs.get(chat_id, [])
    extra = [i for i in group if i != keep]
    _bot_msgs[chat_id] = [keep]
    if extra:
        await _delete_many(bot, chat_id, extra)


async def send_temp(bot: Bot, chat_id: int, text: str, seconds: float = TEMP_SECONDS) -> None:
    """Короткое уведомление: исчезает само через `seconds` секунд, без кнопок."""
    try:
        with ignore():
            msg = await bot.send_message(chat_id, text)
    except TelegramAPIError:
        return
    _spawn(_delete_after(bot, chat_id, msg.message_id, seconds))


async def temp_reply(message: Message, text: str, seconds: float = TEMP_SECONDS) -> None:
    await send_temp(message.bot, message.chat.id, text, seconds)


async def remove_reply_kb(bot: Bot, chat_id: int) -> None:
    """Убирает нижнюю (reply) клавиатуру: Telegram не умеет это без отправки сообщения."""
    try:
        with ignore():
            tmp = await bot.send_message(chat_id, "⏳", reply_markup=ReplyKeyboardRemove())
        await tmp.delete()
    except TelegramAPIError:
        pass