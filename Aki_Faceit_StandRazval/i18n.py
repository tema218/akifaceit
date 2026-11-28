"""Язык интерфейса: русский / английский.

Язык хранится в players.lang ('ru' | 'en'), по умолчанию русский.
Использование:
    lang = await i18n.get_lang(user_id)
    text = i18n.t(lang, "key", name=value)

Новый текст: добавь в _T запись  "ключ": ("русский", "english").
Если ключа нет — вернётся сам ключ, если английского нет — русский.
"""
from pathlib import Path

import aiosqlite


DB_PATH = str(Path(__file__).resolve().with_name("players.db"))  # единая БД независимо от cwd

LANGS = {"ru": "🇷🇺 Русский", "en": "🇬🇧 English"}
DEFAULT_LANG = "ru"

_cache: dict[int, str] = {}
_ready = False


async def init_lang_db() -> None:
    """Добавляет колонку players.lang, если её нет. Вызывается сама при первом обращении,
    так что отдельно из bot.py вызывать не обязательно (но можно)."""
    global _ready
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("PRAGMA table_info(players)")
        cols = {row[1] for row in await cur.fetchall()}
        if cols and "lang" not in cols:
            await db.execute(f"ALTER TABLE players ADD COLUMN lang TEXT NOT NULL DEFAULT '{DEFAULT_LANG}'")
            await db.commit()
        _ready = bool(cols)


async def get_lang(user_id: int) -> str:
    if user_id in _cache:
        return _cache[user_id]
    if not _ready:
        await init_lang_db()
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT lang FROM players WHERE user_id = ?", (user_id,))
        row = await cur.fetchone()
    lang = row[0] if row and row[0] in LANGS else DEFAULT_LANG
    if row:
        _cache[user_id] = lang
    return lang


async def set_lang(user_id: int, lang: str) -> None:
    if lang not in LANGS:
        raise ValueError(lang)
    if not _ready:
        await init_lang_db()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("UPDATE players SET lang = ? WHERE user_id = ?", (lang, user_id))
        await db.commit()
    _cache[user_id] = lang


def t(lang: str, key: str, **kw) -> str:
    pair = _T.get(key)
    if pair is None:
        return key
    text = pair[1] if lang == "en" and len(pair) > 1 and pair[1] else pair[0]
    return text.format(**kw) if kw else text


_T = {
    # ---- общие
    "start_first": ("Сначала нажми /start", "Press /start first"),
    "back": ("⬅️ Назад", "⬅️ Back"),
    "days_short": ("дн.", "d"),
    "hours_short": ("ч.", "h"),

    # ---- главный экран настроек
    "st_title": ("⚙️ <b>Настройки</b>", "⚙️ <b>Settings</b>"),
    "st_nick": ("👤 Ник: <b>{v}</b>", "👤 Nickname: <b>{v}</b>"),
    "st_id": ("🆔 ID: <code>{v}</code> ({note})", "🆔 ID: <code>{v}</code> ({note})"),
    "id_wait": ("сменить можно через {left}", "can be changed in {left}"),
    "id_free": ("можно сменить", "can be changed"),
    "st_avatar": ("🖼 Аватарка: <b>{v}</b>", "🖼 Avatar: <b>{v}</b>"),
    "avatar_own": ("своя", "custom"),
    "avatar_tg": ("из Telegram", "from Telegram"),
    "st_banner": ("🎞 Баннер: <b>{v}</b>", "🎞 Banner: <b>{v}</b>"),
    "banner_own": ("свой", "custom"),
    "banner_std": ("стандартный", "default"),
    "premium_only": (" · смена доступна с ⭐ Premium", " · available with ⭐ Premium"),
    "st_theme": ("🎨 Тема профиля: <b>{v}</b>", "🎨 Profile theme: <b>{v}</b>"),
    "st_lang": ("🌐 Язык интерфейса: <b>{v}</b>", "🌐 Interface language: <b>{v}</b>"),
    "b_nick": ("✏️ Сменить ник", "✏️ Change nickname"),
    "b_id": ("🆔 Сменить ID", "🆔 Change ID"),
    "b_avatar": ("🖼 Сменить аватарку", "🖼 Change avatar"),
    "b_banner": ("🎞 Сменить баннер", "🎞 Change banner"),
    "b_theme": ("🎨 Тема профиля", "🎨 Profile theme"),
    "b_lang": ("🌐 Язык / Language", "🌐 Язык / Language"),

    # ---- язык
    "lang_text": ("🌐 <b>Язык интерфейса</b>\n\nВыбери язык бота.",
                  "🌐 <b>Interface language</b>\n\nChoose the bot's language."),
    "lang_changed": ("✅ Язык изменён: русский.", "✅ Language changed: English."),
    "lang_same": ("Этот язык уже выбран", "This language is already selected"),

    # ---- ник
    "nick_prompt": ("✏️ Введи новый игровой ник (от 2 до 20 символов):",
                    "✏️ Enter a new in-game nickname (2 to 20 characters):"),
    "nick_bad": ("❌ Ник должен быть от 2 до 20 символов. Попробуй ещё раз.",
                 "❌ The nickname must be 2 to 20 characters long. Try again."),
    "nick_done": ("✅ Ник изменён на <b>{v}</b>.", "✅ Nickname changed to <b>{v}</b>."),

    # ---- ID
    "id_cooldown": ("ID можно менять раз в {days} дней. Следующая смена через {left} ({date}).",
                    "You can change your ID once every {days} days. Next change in {left} ({date})."),
    "id_prompt": ("🆔 Введи игровой ID (3–32 символа: буквы, цифры, точка, дефис или подчёркивание).\n\n⚠️ Менять ID можно только раз в {days} дней.",
                  "🆔 Enter your in-game ID (3–32 characters: letters, numbers, dot, hyphen or underscore).\n\n⚠️ You can change your ID only once every {days} days."),
    "id_bad": ("❌ ID должен быть длиной 3–32 символа и содержать только буквы, цифры, дефис, подчёркивание или точку. Попробуй ещё раз.",
               "❌ The ID must be 3–32 characters and contain only letters, numbers, hyphen, underscore or dot. Try again."),
    "id_same": ("❌ Это уже твой текущий ID.", "❌ This is already your current ID."),
    "id_taken": ("❌ Этот игровой ID уже зарегистрирован. Введи другой.",
                 "❌ This in-game ID is already registered. Enter another one."),
    "id_confirm_q": ("Сменить ID <code>{old}</code> → <code>{new}</code>?\n\nСледующая смена будет доступна через {days} дней.",
                     "Change ID <code>{old}</code> → <code>{new}</code>?\n\nThe next change will be available in {days} days."),
    "b_confirm": ("✅ Подтвердить", "✅ Confirm"),
    "b_cancel": ("✖️ Отмена", "✖️ Cancel"),
    "stale": ("Это окно устарело", "This window is outdated"),
    "id_recent": ("ID уже менялся недавно.", "Your ID was changed recently."),
    "id_taken_now": ("❌ Этот ID только что заняли. Введи другой ID:",
                     "❌ This ID has just been taken. Enter another ID:"),
    "id_changed_toast": ("ID изменён", "ID changed"),
    "id_changed": ("✅ ID изменён на <code>{v}</code>.", "✅ ID changed to <code>{v}</code>."),
    "text_only": ("❌ Отправь, пожалуйста, текстовое сообщение.", "❌ Please send a text message."),

    # ---- аватарка / баннер
    "avatar_text": (
        "🖼 <b>Аватарка</b>\n\nОтправь фото — оно станет аватаркой в профиле (по центру обрежется до квадрата).\n"
        "Чтобы не терять качество, картинку можно отправить файлом.",
        "🖼 <b>Avatar</b>\n\nSend a photo — it will become your profile avatar (cropped to a square from the center).\n"
        "To keep the quality, you can send the image as a file."),
    "banner_text": (
        "🎞 <b>Баннер профиля</b>\n\nОтправь фото — оно станет фоном шапки профиля (там, где аватарка, ник и роли).\n"
        "Подойдёт любая картинка, лучше широкая (например 2100×300). После загрузки ты сможешь двигать её "
        "стрелками и менять масштаб. Чтобы не терять качество, отправляй её файлом.",
        "🎞 <b>Profile banner</b>\n\nSend a photo — it will become the background of your profile header "
        "(behind the avatar, nickname and roles).\nAny image works, a wide one is best (e.g. 2100×300). "
        "After uploading you can move it with the arrows and change the zoom. To keep the quality, send it as a file."),
    "avatar_reset_b": ("🗑 Вернуть аватарку из Telegram", "🗑 Restore Telegram avatar"),
    "banner_reset_b": ("🗑 Вернуть стандартный баннер", "🗑 Restore default banner"),
    "avatar_done": ("✅ Аватарка обновлена.", "✅ Avatar updated."),
    "banner_done": ("✅ Баннер обновлён.", "✅ Banner updated."),
    "avatar_reset_done": ("✅ Аватарка сброшена — теперь берётся из Telegram.",
                          "✅ Avatar reset — your Telegram avatar is used now."),
    "banner_reset_done": ("✅ Баннер сброшен на стандартный.", "✅ Banner reset to default."),
    "b_banner_pos": ("🎯 Положение баннера", "🎯 Banner position"),
    "banner_need_premium": ("Смена баннера доступна только с Premium. Оформить его можно в магазине.",
                            "Changing the banner requires Premium. You can get it in the shop."),
    "banner_premium_ended": ("❌ Premium закончился — смена баннера недоступна.",
                             "❌ Your Premium has expired — banner changes are unavailable."),
    "ok_toast": ("Готово", "Done"),
    "not_image": ("❌ Это не картинка. Отправь фото или изображение файлом.",
                  "❌ This is not an image. Send a photo or an image file."),
    "too_big": ("❌ Файл слишком большой (максимум 15 МБ).", "❌ The file is too large (15 MB max)."),
    "download_fail": ("❌ Не удалось скачать файл. Попробуй ещё раз.", "❌ Could not download the file. Try again."),
    "read_fail": ("❌ Не получилось прочитать картинку. Отправь другое фото (JPG, PNG, WebP).",
                  "❌ Could not read the image. Send another photo (JPG, PNG, WebP)."),
    "profile_now": ("Так теперь выглядит твой профиль.", "This is how your profile looks now."),
    "image_expected": ("❌ Отправь фото или картинку файлом.", "❌ Send a photo or an image file."),

    # ---- положение баннера
    "bnr_text": (
        "🎯 <b>Положение баннера</b>\nСтрелки двигают картинку в нужную сторону, ➕/➖ меняют масштаб. "
        "Когда всё устраивает — нажми «Готово».",
        "🎯 <b>Banner position</b>\nThe arrows move the image, ➕/➖ change the zoom. "
        "When you're happy with it, press “Done”."),
    "b_center": ("🎯 По центру", "🎯 Center"),
    "b_zout": ("➖ Мельче", "➖ Smaller"),
    "b_zin": ("➕ Крупнее", "➕ Larger"),
    "b_done": ("✅ Готово", "✅ Done"),
    "bnr_premium_ended": ("Premium закончился — смена баннера недоступна.",
                          "Your Premium has expired — banner changes are unavailable."),
    "bnr_need_premium": ("Смена баннера доступна только с Premium.", "Changing the banner requires Premium."),
    "bnr_upload_first": ("Сначала загрузи баннер.", "Upload a banner first."),
    "bnr_axis_full": ("По этой стороне картинка уже вписана целиком — нажми ➕ Крупнее, и её можно будет двигать.",
                      "The image already fits fully on this axis — press ➕ Larger and you'll be able to move it."),
    "bnr_edge": ("Дальше двигать некуда", "Can't move any further"),
    "bnr_centered": ("Уже по центру", "Already centered"),
    "bnr_zoom_max": ("Это максимальный масштаб", "This is the maximum zoom"),
    "bnr_zoom_min": ("Это минимальный масштаб", "This is the minimum zoom"),
    "bnr_saved_toast": ("Сохранено", "Saved"),
    "bnr_saved": ("✅ Положение баннера сохранено.", "✅ Banner position saved."),

    # ---- тема профиля
    "theme_caption": (
        "🎨 <b>Тема профиля</b>\nСейчас: <b>{v}</b>\n\nВыбери тему — карточка выше обновится сразу.",
        "🎨 <b>Profile theme</b>\nCurrent: <b>{v}</b>\n\nPick a theme — the card above updates instantly."),
    "theme_need_premium": ("Смена темы профиля доступна только с Premium. Оформить его можно в магазине.",
                           "Changing the profile theme requires Premium. You can get it in the shop."),
    "theme_unavailable": ("Эта тема недоступна", "This theme is unavailable"),
    "theme_premium_ended": ("Premium закончился — смена темы недоступна.",
                            "Your Premium has expired — theme changes are unavailable."),
    "theme_same": ("Эта тема уже выбрана", "This theme is already selected"),

    # ---- магазин
    "shop_title": ("🛍 <b>Магазин</b>\n\n⭐ <b>Premium</b>\n", "🛍 <b>Shop</b>\n\n⭐ <b>Premium</b>\n"),
    "perks": (
        "• <b>+25% ELO</b> за каждую победу\n"
        "• <b>Пати на 3 игрока</b> вместо 2 — если ты лидер пати\n"
        "• <b>Приоритет капитана</b> — в первую очередь капитаном выбирают тебя\n"
        "• <b>Приоритет хоста</b> — в первую очередь хостом матча выбирают тебя\n"
        "• <b>Приоритет в поддержке</b> — твои обращения разбираются первыми\n"
        "• <b>Плашка PREMIUM</b> в профиле — цвет подстраивается под твою тему\n"
        "• <b>Темы профиля</b> и <b>свой баннер</b> в шапке профиля",
        "• <b>+25% ELO</b> for every win\n"
        "• <b>Party of 3</b> instead of 2 — when you are the party leader\n"
        "• <b>Captain priority</b> — you are picked as team captain first\n"
        "• <b>Host priority</b> — you are picked as match host first\n"
        "• <b>Support priority</b> — your requests are handled first\n"
        "• <b>PREMIUM badge</b> in your profile — its color matches your theme\n"
        "• <b>Profile themes</b> and a <b>custom banner</b> in the profile header"),
    "prem_active": ("✅ Premium активен до <b>{date}</b>", "✅ Premium is active until <b>{date}</b>"),
    "prem_inactive": ("Premium не активен", "Premium is not active"),
    "shop_hint": ("Выбери срок. Если Premium уже активен — дни прибавятся к текущему сроку.",
                  "Choose a duration. If Premium is already active, the days are added to the current term."),
    "plan_30": ("30 дней", "30 days"),
    "plan_90": ("90 дней", "90 days"),
    "shop_custom_b": ("🎨 Кастомизация (скоро)", "🎨 Customization (soon)"),
    "shop_custom_alert": ("Кастомизация скоро появится", "Customization is coming soon"),
    "plan_unavailable": ("Этот тариф недоступен", "This plan is unavailable"),
    "buy_text": (
        "⭐ <b>Premium · {plan}</b>\n\nСтоимость: <b>{rub} ₽</b> или <b>{stars} ⭐</b>\n\n"
        "Нажми кнопку ниже и напиши администратору, а в сообщении укажи свой ID: <code>{uid}</code>\n\n"
        "После оплаты Premium будет выдан вручную.",
        "⭐ <b>Premium · {plan}</b>\n\nPrice: <b>{rub} ₽</b> or <b>{stars} ⭐</b>\n\n"
        "Press the button below and message the administrator, including your ID: <code>{uid}</code>\n\n"
        "After payment, Premium will be granted manually."),
    "buy_btn": ("💬 Написать для оплаты", "💬 Message to pay"),
    "buy_nobtn": ("\n\n⚠️ Не удалось создать кнопку, напиши в поддержку через меню.",
                  "\n\n⚠️ Could not create the button, please contact support via the menu."),

    # ================= bot.py: меню, регистрация =================
    "hello_new": ("🎉 Добро пожаловать", "🎉 Welcome"),
    "hello_back": ("👋 Привет", "👋 Hi"),
    "pick_action": ("⬇️ <b>Выберите действие в меню ниже</b> ⬇️", "⬇️ <b>Choose an action in the menu below</b> ⬇️"),
    "m_play": ("▶️ Играть", "▶️ Play"),
    "m_profile": ("👤 Профиль", "👤 Profile"),
    "m_party": ("👥 Пати", "👥 Party"),
    "m_clans": ("🛡 Кланы", "🛡 Clans"),
    "m_rules": ("📜 Правила", "📜 Rules"),
    "m_rating": ("🏆 Рейтинг", "🏆 Leaderboard"),
    "m_shop": ("🛍 Магазин", "🛍 Shop"),
    "m_settings": ("⚙️ Настройки", "⚙️ Settings"),
    "m_support": ("💬 Поддержка", "💬 Support"),
    "m_tournaments": ("🏆 Турниры", "🏆 Tournaments"),
    "reg_nick": ("Введи свой игровой ник:", "Enter your in-game nickname:"),
    "reg_nick_bad": ("❌ Ник должен быть от 2 до 20 символов. Попробуй ещё раз.",
                     "❌ The nickname must be 2 to 20 characters long. Try again."),
    "reg_id": ("Теперь введи свой игровой ID:", "Now enter your in-game ID:"),
    "reg_id_bad": ("❌ Игровой ID должен быть длиной 3–32 символа и содержать буквы, цифры, дефис, подчёркивание или точку. Попробуй ещё раз.",
                   "❌ The in-game ID must be 3–32 characters and contain letters, numbers, hyphen, underscore or dot. Try again."),
    "reg_id_taken": ("❌ Этот игровой ID уже зарегистрирован. Введи другой ID или обратись к администратору, если это твой аккаунт.",
                     "❌ This in-game ID is already registered. Enter another ID or contact the administrator if it's your account."),
    "reg_device": ("С какого устройства ты играешь?", "Which device do you play on?"),
    "reg_id_taken_short": ("❌ Этот игровой ID уже зарегистрирован. Введи другой ID:",
                           "❌ This in-game ID is already registered. Enter another ID:"),
    "stale_start": ("Это окно устарело, нажми /start", "This window is outdated, press /start"),
    "pick_device_btn": ("❌ Выбери устройство кнопкой выше.", "❌ Choose a device with the buttons above."),
    "soon": ("Этот раздел скоро будет доступен", "This section will be available soon"),

    # ---- поиск матча
    "mode_select": ("🔍 <b>Поиск матча</b>\n\nВыбери режим, и мы подберём тебе матч.",
                    "🔍 <b>Matchmaking</b>\n\nChoose a mode and we'll find you a match."),
    "cancel_search_b": ("✖️ Отменить поиск", "✖️ Cancel search"),
    "search_text": ("🔍 <b>Поиск матча {mode}</b>\n\n🎖 ELO {elo} (ур. {lvl})\nИгроков в поиске: {n}\n\nВремя поиска: {time}",
                    "🔍 <b>Searching for a {mode} match</b>\n\n🎖 ELO {elo} (lvl {lvl})\nPlayers searching: {n}\n\nSearch time: {time}"),
    "match_found": ("✅ <b>Матч найден! {mode}</b>\n\n<b>Команда 1</b>\n{a}\n\n<b>Команда 2</b>\n{b}\n\n🔒 Выйти из матча нельзя, пока он не завершится.",
                    "✅ <b>Match found! {mode}</b>\n\n<b>Team 1</b>\n{a}\n\n<b>Team 2</b>\n{b}\n\n🔒 You can't leave the match until it ends."),
    "team_line": ("• {nick} (ур. {lvl})", "• {nick} (lvl {lvl})"),
    "already_searching": ("Ты уже в поиске матча", "You are already searching for a match"),
    "search_cancelled": ("Поиск матча отменён.", "Matchmaking cancelled."),

    # ---- профиль / история
    "hist_btn": ("🕘 История матчей", "🕘 Match history"),
    "mode_all": ("Все режимы", "All modes"),
    "hist_head": ("<b>История матчей</b> · 1\nВсе сезоны\n\n", "<b>Match history</b> · 1\nAll seasons\n\n"),
    "hist_empty": ("📊 У тебя пока нет сыгранных матчей.", "📊 You haven't played any matches yet."),
    "win": ("🟢 Победа", "🟢 Victory"),
    "loss": ("🔴 Поражение", "🔴 Defeat"),
    "profile_caption": ("<b>Профиль игрока</b> · Сезон {season}", "<b>Player profile</b> · Season {season}"),
    "prem_until_line": ("\n⭐ Premium до {date}", "\n⭐ Premium until {date}"),

    # ---- рейтинг
    "rating_title": ("🏆 <b>Рейтинг</b> · Топ {n}", "🏆 <b>Leaderboard</b> · Top {n}"),
    "rating_empty": ("Пока в рейтинге нет игроков.", "There are no players in the leaderboard yet."),
    "rating_line": ("      ур. {lvl} · ELO {elo}", "      lvl {lvl} · ELO {elo}"),

    # ---- пати
    "party_title": ("👥 <b>Пати</b> · {n}/{max}", "👥 <b>Party</b> · {n}/{max}"),
    "party_rating": ("ELO {elo} (ур. {lvl})", "ELO {elo} (lvl {lvl})"),
    "party_find_b": ("🔎 Найти игрока", "🔎 Find player"),
    "party_kick_b": ("🚫 Исключить", "🚫 Kick"),
    "party_disband_b": ("💥 Распустить", "💥 Disband"),
    "party_leave_b": ("🚪 Выйти из пати", "🚪 Leave party"),
    "party_create_b": ("✅ Создать", "✅ Create"),
    "party_empty": ("👥 <b>Пати</b>\n\nУ тебя пока нет активной пати.\nСоздай её, чтобы попасть с друзьями в одну команду.",
                    "👥 <b>Party</b>\n\nYou don't have an active party yet.\nCreate one to play on the same team as your friends."),
    "party_find_prompt": ("🔎 <b>Найти игрока</b>\n\nВведи игровой ID игрока, которого хочешь пригласить в пати:",
                          "🔎 <b>Find player</b>\n\nEnter the in-game ID of the player you want to invite to your party:"),
    "party_find_fail": ("🔎 <b>Найти игрока</b>\n\n❌ {text}\n\nВведи игровой ID ещё раз:",
                        "🔎 <b>Find player</b>\n\n❌ {text}\n\nEnter the in-game ID again:"),
    "party_only_leader_invite": ("Приглашать может только лидер пати", "Only the party leader can invite"),
    "party_full_alert": ("Пати заполнена", "The party is full"),
    "party_not_leader": ("Ты больше не лидер пати.", "You are no longer the party leader."),
    "pf_digits": ("Игровой ID должен содержать 3–32 символа: буквы, цифры, дефис, подчёркивание или точку.",
                  "The in-game ID must be 3–32 characters: letters, numbers, hyphen, underscore or dot."),
    "pf_full": ("Пати заполнена.", "The party is full."),
    "pf_notfound": ("Игрок с таким ID не найден. Он должен быть зарегистрирован в боте.",
                    "No player with this ID was found. They must be registered in the bot."),
    "pf_self": ("Нельзя пригласить самого себя.", "You can't invite yourself."),
    "pf_inparty": ("Этот игрок уже состоит в пати.", "This player is already in a party."),
    "pf_invited": ("Этому игроку приглашение уже отправлено.", "An invitation has already been sent to this player."),
    "pf_blocked": ("Не удалось отправить приглашение: игрок заблокировал бота.",
                   "Could not send the invitation: the player has blocked the bot."),
    "party_default_nick": ("Игрок", "Player"),
    "invite_accept_b": ("✅ Согласиться", "✅ Accept"),
    "invite_decline_b": ("❌ Отклонить", "❌ Decline"),
    "invite_text": ("👥 <b>Приглашение в пати</b>\n\nИгрок <b>{nick}</b> приглашает тебя в свою пати.",
                    "👥 <b>Party invitation</b>\n\nPlayer <b>{nick}</b> invites you to their party."),
    "invite_sent": ("📨 Приглашение отправлено игроку <b>{nick}</b>. Ждём ответ.",
                    "📨 Invitation sent to <b>{nick}</b>. Waiting for a reply."),
    "send_id_text": ("❌ Отправь игровой ID текстом.", "❌ Send the in-game ID as text."),
    "invite_expired": ("Это приглашение больше не действует", "This invitation is no longer valid"),
    "invite_expired_dot": ("Это приглашение больше не действует.", "This invitation is no longer valid."),
    "you_declined": ("❌ Ты отклонил приглашение в пати.", "❌ You declined the party invitation."),
    "they_declined": ("❌ Игрок <b>{nick}</b> отклонил приглашение в пати.", "❌ Player <b>{nick}</b> declined the party invitation."),
    "party_disbanded_already": ("Эта пати уже распущена.", "This party has already been disbanded."),
    "in_other_party": ("Ты уже состоишь в другой пати.", "You are already in another party."),
    "party_no_slots": ("В этой пати уже нет мест.", "This party has no free slots."),
    "they_cant_join": ("⚠️ Игрок <b>{nick}</b> не смог войти: пати заполнена.", "⚠️ Player <b>{nick}</b> couldn't join: the party is full."),
    "you_in_party": ("Ты в пати!", "You're in the party!"),
    "they_joined": ("✅ Игрок <b>{nick}</b> принял приглашение и вступил в пати.", "✅ Player <b>{nick}</b> accepted the invitation and joined the party."),
    "only_leader": ("Это может сделать только лидер пати", "Only the party leader can do this"),
    "nobody_to_kick": ("В пати нет игроков, которых можно исключить.", "There are no players to kick."),
    "kick_title": ("🚫 <b>Исключить из пати</b>\n\nВыбери игрока:", "🚫 <b>Kick from party</b>\n\nChoose a player:"),
    "not_in_party_anymore": ("Этого игрока уже нет в пати", "This player is no longer in the party"),
    "you_kicked": ("🚫 Тебя исключили из пати.", "🚫 You were kicked from the party."),
    "player_kicked": ("🚫 Игрок <b>{nick}</b> исключён из пати.", "🚫 Player <b>{nick}</b> was kicked from the party."),
    "party_disbanded": ("Пати распущена.", "The party was disbanded."),
    "not_in_party": ("Ты не состоишь в пати", "You are not in a party"),
    "not_in_party_dot": ("Ты не состоишь в пати.", "You are not in a party."),
    "leader_only_disband": ("Лидер может только распустить пати", "The leader can only disband the party"),
    "you_left": ("Ты покинул пати.", "You left the party."),
    "player_left": ("🚪 Игрок <b>{nick}</b> покинул пати.", "🚪 Player <b>{nick}</b> left the party."),

    # ---- правила
    "rules": (
        "📜 <b>РЕГЛАМЕНТ AKI FACEIT</b>\n\n"
        "<b>1. Преимущество в игре</b>\n"
        "1.1. Использование читов и любого ПО. Наказывается <b>баном</b> на проекте.\n"
        "1.2. Использование различных скриптов, приложений для прицела и т.д. Наказывается <b>предупреждением</b>.\n"
        "1.3. Использование багов игры или проекта ради своей выгоды. Наказывается <b>предупреждением</b>.\n\n"
        "<b>2. Оскорбление</b>\n"
        "2.1. Оскорбление в сторону игроков запрещено. Наказывается <b>предупреждением</b>.\n"
        "2.2. Оскорбление администрации строго запрещено. Наказывается <b>мутом на 24 часа и предупреждением</b>.\n"
        "2.3. Оскорбление владельца запрещено. Наказывается <b>баном</b>.\n\n"
        "<b>3. Выход из игры</b>\n"
        "3.1. При выходе из игры, не завершив матч, вам регистрируется счёт 0 0 8. Наказывается <b>мутом на 12 часов</b>.\n"
        "3.2. Багать КД строго запрещено. Наказывается <b>мутом на 24 часа и предупреждением</b>.\n"
        "3.3. Если игрок был в лобби проекта, но не зашёл в лобби игры, ему выдаётся <b>предупреждение</b>.\n\n"
        "<b>4. Незнание регламента не освобождает вас от наказания.</b>\n\n"
        "<b>5. Система предупреждений</b>\n"
        "5.1. Три предупреждения — <b>бан</b>.\n"
        "5.2. Если нарушение слишком сильное, администрация может забанить игрока независимо от количества предупреждений.\n\n"
        "🚨 <b>Нашли нарушителя?</b> Зафиксируйте нарушение и отправьте тикет на игрока в разделе «Поддержка», указав:\n"
        "1. Ник нарушителя\n"
        "2. ID нарушителя\n"
        "3. Пункт нарушения и секунду в видео-доказательстве, на которой оно произошло\n"
        "4. Все файлы, где видно, что игрок нарушал правила",
        "📜 <b>AKI FACEIT RULES</b>\n\n"
        "<b>1. Unfair advantage</b>\n"
        "1.1. Using cheats or any third-party software. Punishment: <b>ban</b> from the project.\n"
        "1.2. Using scripts, crosshair apps, etc. Punishment: <b>warning</b>.\n"
        "1.3. Exploiting game or project bugs for your own benefit. Punishment: <b>warning</b>.\n\n"
        "<b>2. Insults</b>\n"
        "2.1. Insulting other players is prohibited. Punishment: <b>warning</b>.\n"
        "2.2. Insulting the administration is strictly prohibited. Punishment: <b>24-hour mute and a warning</b>.\n"
        "2.3. Insulting the owner is prohibited. Punishment: <b>ban</b>.\n\n"
        "<b>3. Leaving the game</b>\n"
        "3.1. If you leave a game without finishing the match, a 0-0-8 score is registered for you. Punishment: <b>12-hour mute</b>.\n"
        "3.2. Bugging the cooldown (КД) is strictly prohibited. Punishment: <b>24-hour mute and a warning</b>.\n"
        "3.3. If a player was in the project lobby but did not join the game lobby, they receive a <b>warning</b>.\n\n"
        "<b>4. Ignorance of the rules does not exempt you from punishment.</b>\n\n"
        "<b>5. Warning system</b>\n"
        "5.1. Three warnings — <b>ban</b>.\n"
        "5.2. If a violation is severe enough, the administration may ban a player regardless of the number of warnings.\n\n"
        "🚨 <b>Found a rule-breaker?</b> Record the violation and send a ticket about the player in the “Support” section, including:\n"
        "1. The violator's nickname\n"
        "2. The violator's ID\n"
        "3. The rule that was broken and the second in the video evidence where it happened\n"
        "4. All files showing that the player broke the rules"),

    # ================= support.py =================
    "sp_title": ("💬 <b>Поддержка</b>", "💬 <b>Support</b>"),
    "sp_new_b": ("📝 Отправить запрос", "📝 Send a request"),
    "sp_list_b": ("📨 Мои запросы", "📨 My requests"),
    "sp_prompt": ("💬 Опиши ситуацию (20–1500 символов). Можно сразу приложить доказательства.",
                  "💬 Describe the situation (20–1500 characters). You can attach evidence right away."),
    "sp_done_b": ("✅ Готово", "✅ Done"),
    "sp_clear_b": ("🗑 Убрать все файлы", "🗑 Remove all files"),
    "sp_revoke_b": ("❌ Отозвать", "❌ Withdraw"),
    "sp_to_list_b": ("⬅️ К списку", "⬅️ To the list"),
    "sp_desc_bad": ("❌ Описание должно быть от 20 до 1500 символов. Попробуй ещё раз.",
                    "❌ The description must be 20 to 1500 characters long. Try again."),
    "sp_attach": ("📎 Приложи до пяти фото или видео, затем нажми «Готово».\nФайлов: 0/5",
                  "📎 Attach up to five photos or videos, then press “Done”.\nFiles: 0/5"),
    "sp_files_removed": ("Файлы удалены.\nФайлов: 0/5", "Files removed.\nFiles: 0/5"),
    "sp_too_many": ("❌ Можно приложить не больше пяти файлов.", "❌ You can attach no more than five files."),
    "sp_file_added": ("Файл добавлен.\nФайлов: {n}/{max}", "File added.\nFiles: {n}/{max}"),
    "sp_wrong_input": ("❌ Пришли фото или видео либо нажми «Готово».", "❌ Send a photo or video, or press “Done”."),
    "sp_fill_first": ("Сначала заполни описание.", "Fill in the description first."),
    "sp_preview": (
        "🔎 <b>Проверь запрос</b>\nТип: Обращение в поддержку\nПричина: Другое\n\n<blockquote>{desc}</blockquote>\nФайлов: {n}/5\n\nПодтверди отправку:",
        "🔎 <b>Check your request</b>\nType: Support request\nReason: Other\n\n<blockquote>{desc}</blockquote>\nFiles: {n}/5\n\nConfirm sending:"),
    "sp_edit_b": ("✏️ Изменить", "✏️ Edit"),
    "sp_send_b": ("📤 Отправить", "📤 Send"),
    "sp_edit_prompt": ("Напиши новое описание (20–1500 символов):", "Write a new description (20–1500 characters):"),
    "sp_sent": ("✅ Запрос <b>#{rid}</b> отправлен в поддержку.\n\n", "✅ Request <b>#{rid}</b> was sent to support.\n\n"),
    "sp_sent_toast": ("Отправлено!", "Sent!"),
    "sp_my": ("📨 <b>Мои запросы</b>", "📨 <b>My requests</b>"),
    "sp_none": ("\n\nУ тебя пока нет обращений в поддержку.", "\n\nYou have no support requests yet."),
    "sp_item": ("{icon} #{rid} · Запрос · {status}", "{icon} #{rid} · Request · {status}"),
    "sp_not_found": ("Запрос не найден.", "Request not found."),
    "sp_view": ("💬 <b>Обращение в поддержку · #{rid}</b>\nПричина: {reason}\nСтатус: {status}\n\n<b>Описание</b>\n<blockquote>{desc}</blockquote>",
                "💬 <b>Support request · #{rid}</b>\nReason: {reason}\nStatus: {status}\n\n<b>Description</b>\n<blockquote>{desc}</blockquote>"),
    "sp_closed": ("Этот запрос уже закрыт.", "This request is already closed."),
    "sp_revoked": ("🚫 Обращение <b>#{rid}</b> отозвано.", "🚫 Request <b>#{rid}</b> was withdrawn."),
    "sp_revoked_toast": ("Запрос отозван.", "Request withdrawn."),
    "sp_reply_msg": ("💬 <b>Ответ поддержки · #{rid}</b>\n\n{text}", "💬 <b>Support reply · #{rid}</b>\n\n{text}"),
    "st_Новый": ("Новый", "New"),
    "st_В работе": ("В работе", "In progress"),
    "st_Решён": ("Решён", "Resolved"),
    "st_Отозван": ("Отозван", "Withdrawn"),
    "rs_Другое": ("Другое", "Other"),
}