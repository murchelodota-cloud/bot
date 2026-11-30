"""Telegram-бот «Тайный Санта».

Организатор создаёт игру (название, цена подарка от и до, дата обмена), зовёт участников по ссылке,
они заполняют пожелания (или выбирают вид подарка) и адрес ПВЗ, организатор проводит жеребьёвку.
Участие можно ограничить активными участниками выбранного чата: минимум сообщений и дней в чате.
После жеребьёвки: анонимная переписка Санта ↔ подопечный и отметки «отправил / получил».
"""
import asyncio
import html
import logging
import os
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardButton, InlineKeyboardMarkup, Message

from db import DB

MIN_PLAYERS = 3
router = Router()
db: DB = None  # создаётся в main()
esc = html.escape


# ---------------------------------------------------------------- состояния
class NewGame(StatesGroup):
    title = State()
    price_from = State()
    price_to = State()
    date = State()


class Profile(StatesGroup):
    name = State()
    wishes = State()
    gift = State()      # пожеланий нет — выбор вида подарка
    details = State()   # куда отправить NFT / деньги
    pvz = State()       # адрес пункта выдачи


class EditGame(StatesGroup):
    value = State()


class Anon(StatesGroup):
    text = State()


# ---------------------------------------------------------------- клавиатуры
def kb(*rows) -> InlineKeyboardMarkup:
    """kb([("текст", "data"), ...], ...) — каждая позиция это ряд кнопок."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows if row
    ])


MENU = kb([("🎁 Создать игру", "new")], [("📋 Мои игры", "my")])
SKIP = kb([("Пропустить", "skip")])
MENU_TEXT = (
    "🎅 <b>Тайный Санта</b>\n\n"
    "Создайте игру, отправьте друзьям ссылку — после жеребьёвки каждый узнает, "
    "кому готовит подарок, и увидит его пожелания."
)


async def invite_link(bot: Bot, game) -> str:
    me = await bot.me()
    return f"https://t.me/{me.username}?start=join_{game['code']}"


async def notify(bot: Bot, user_id: int, text: str, markup=None) -> bool:
    try:
        await bot.send_message(user_id, text, reply_markup=markup)
        return True
    except Exception as e:  # человек мог остановить бота
        logging.info("не доставлено %s: %s", user_id, e)
        return False


GIFT_TYPES = {
    "nft": "🖼 NFT",
    "card": "💳 Деньги на карту",
    "crypto": "🪙 Деньги криптой",
    "pvz": "📦 Подарок на выбор Санты с доставкой в ПВЗ",
}
DETAILS_PROMPT = {
    "nft": "Куда отправить NFT? Напишите @username в Telegram или адрес кошелька.",
    "card": "Куда перевести деньги? Напишите банк и номер телефона для перевода по СБП (или номер карты). Это увидит только ваш Санта.",
    "crypto": "Напишите монету, сеть и адрес кошелька. Например: USDT, сеть TRC-20, адрес T…",
}
PVZ_PROMPT = (
    "📦 Адрес пункта выдачи, куда Санта может отправить подарок.\n\n"
    "Напишите сервис (Ozon, Wildberries, Яндекс Маркет, СДЭК…), город и адрес пункта. "
    "Если для получения нужны ФИО и телефон — добавьте их. Адрес увидит только ваш Санта."
)
MEMBER_STATUSES = {"creator", "administrator", "member", "restricted"}


def parse_int(text: str) -> int | None:
    digits = "".join(ch for ch in text if ch.isdigit())
    return int(digits) if digits and len(digits) <= 9 else None


def price_text(game) -> str:
    lo, hi = game["price_from"], game["price_to"]
    if lo and hi:
        return f"от {lo} до {hi} ₽"
    if lo:
        return f"от {lo} ₽"
    if hi:
        return f"до {hi} ₽"
    return esc(game["budget"] or "")


def conditions_text(game) -> str:
    if not game["chat_id"]:
        return ""
    parts = [f"быть участником чата «{esc(game['chat_title'])}»"]
    if game["min_msgs"]:
        parts.append(f"от {game['min_msgs']} сообщений в нём")
    if game["min_days"]:
        parts.append(f"от {game['min_days']} дн. в чате")
    return "Условия участия: " + ", ".join(parts)


def filled(p) -> bool:
    """Участник указал, что ему дарить: пожелания или вид подарка."""
    return bool(p["wishes"] or p["gift_type"])


def gift_text(p, own=False) -> str:
    """Что дарить этому участнику: пожелания либо выбранный вид подарка, плюс ПВЗ."""
    lines = []
    if p["wishes"]:
        lines.append(f"Пожелания: {esc(p['wishes'])}")
    elif p["gift_type"]:
        lines.append(f"Пожеланий нет, подарок: {GIFT_TYPES.get(p['gift_type'], p['gift_type'])}")
        if p["gift_details"]:
            lines.append(f"Куда отправить: {esc(p['gift_details'])}")
    else:
        lines.append("Пожелания: не заполнены" if own else "Пожелания: не указаны — можно спросить анонимно")
    if p["pvz"]:
        lines.append(f"ПВЗ для доставки: {esc(p['pvz'])}")
    return "\n".join(lines)


async def is_member(bot: Bot, chat_id: int, user_id: int) -> bool:
    try:
        return (await bot.get_chat_member(chat_id, user_id)).status in MEMBER_STATUSES
    except Exception:
        return False


async def check_conditions(bot: Bot, game, user_id: int) -> str | None:
    """Текст отказа, если человек не проходит условия игры; None — если можно вступать."""
    if not game["chat_id"] or game["owner_id"] == user_id:
        return None
    title = esc(game["chat_title"])
    if not await is_member(bot, game["chat_id"], user_id):
        return f"В эту игру принимают только участников чата «{title}»."
    msgs, first = db.chat_stat(game["chat_id"], user_id)
    days = int((time.time() - first) // 86400) if first else 0
    problems = []
    if msgs < game["min_msgs"]:
        problems.append(f"сообщений в чате: {msgs} из {game['min_msgs']}")
    if days < game["min_days"]:
        problems.append(f"дней в чате: {days} из {game['min_days']}")
    if not problems:
        return None
    return (f"Пока не выполнены условия участия (чат «{title}»):\n• " + "\n• ".join(problems)
            + "\n\nКогда условия выполнятся, откройте ссылку-приглашение ещё раз.")


def game_info(game) -> str:
    lines = [f"🎁 <b>{esc(game['title'])}</b>"]
    if price := price_text(game):
        lines.append(f"Цена подарка: {price}")
    if game["date"]:
        lines.append(f"Дата обмена: {esc(game['date'])}")
    if game["rules"]:
        lines.append(f"Правила: {esc(game['rules'])}")
    if cond := conditions_text(game):
        lines.append(cond)
    return "\n".join(lines)


async def card(bot: Bot, game, user_id: int):
    """Текст и кнопки карточки игры — зависят от роли и от того, прошла ли жеребьёвка."""
    gid = game["id"]
    players = db.players(gid)
    me = db.player(gid, user_id)
    owner = game["owner_id"] == user_id
    text = [game_info(game), f"Участников: {len(players)}"]
    rows = []

    if not game["drawn"]:
        text.append("Жеребьёвка ещё не проведена.")
        if owner:
            text.append(f"\nСсылка для приглашения:\n{await invite_link(bot, game)}")
        if me:
            text.append("\n<b>Ваша анкета</b>\n" + gift_text(me, own=True))
            rows.append([("✏️ Моя анкета", f"prof:{gid}"), ("🚪 Выйти", f"leave:{gid}")])
        else:
            rows.append([("🎅 Участвовать", f"join:{gid}")])
        if owner:
            rows.append([("👥 Участники", f"plist:{gid}"), ("🚫 Исключения", f"excl:{gid}")])
            rows.append([("💬 Условия участия", f"chat:{gid}")])
            rows.append([("🎲 Провести жеребьёвку", f"draw:{gid}")])
            rows.append([("🔔 Напомнить про анкету", f"remind:{gid}")])
            rows.append([("⚙️ Настройки", f"edit:{gid}"), ("🗑 Удалить", f"del:{gid}")])
    else:
        text.append("Жеребьёвка проведена ✅")
        if me and me["target_id"]:
            target = db.player(gid, me["target_id"])
            text.append(f"\n🎯 Вы дарите подарок: <b>{esc(target['name'])}</b>")
            text.append(gift_text(target))
            rows.append([("✉️ Написать подопечному", f"msgt:{gid}")])
            rows.append([("✉️ Написать своему Санте", f"msgs:{gid}")])
            status = []
            if not me["sent"]:
                status.append(("📦 Я отправил подарок", f"sent:{gid}"))
            if not me["received"]:
                status.append(("🎉 Я получил подарок", f"got:{gid}"))
            rows.append(status)
            rows.append([("✏️ Моя анкета", f"prof:{gid}")])
        if owner:
            rows.append([("👥 Статусы участников", f"plist:{gid}"), ("🔔 Напомнить", f"remind:{gid}")])
            rows.append([("🔍 Кто кому дарит", f"pairs:{gid}"), ("🗑 Удалить", f"del:{gid}")])
    rows.append([("⬅️ Мои игры", "my")])
    return "\n".join(text), kb(*rows)


async def show_card(bot: Bot, chat_id: int, game, user_id: int):
    text, markup = await card(bot, game, user_id)
    await bot.send_message(chat_id, text, reply_markup=markup, disable_web_page_preview=True)


async def access(cb: CallbackQuery, owner_only=False, member_only=False):
    """Игра из callback_data вида 'действие:id[:...]' с проверкой прав. None — если нельзя."""
    game = db.game(int(cb.data.split(":")[1]))
    if not game:
        await cb.answer("Игра не найдена — возможно, её удалили.", show_alert=True)
        return None
    is_owner = game["owner_id"] == cb.from_user.id
    is_player = db.player(game["id"], cb.from_user.id) is not None
    if owner_only and not is_owner:
        await cb.answer("Это может только организатор.", show_alert=True)
        return None
    if member_only and not (is_owner or is_player):
        await cb.answer("Вы не участвуете в этой игре.", show_alert=True)
        return None
    return game


# ---------------------------------------------------------------- учёт активности в чатах
@router.message(F.chat.type.in_({"group", "supergroup"}))
async def group_message(msg: Message):
    """В группах бот только считает сообщения — они нужны для условий участия."""
    db.touch_chat(msg.chat.id, msg.chat.title or "")
    if msg.from_user and not msg.from_user.is_bot and not (msg.new_chat_members or msg.left_chat_member):
        db.count_message(msg.chat.id, msg.from_user.id)


@router.my_chat_member()
async def bot_membership(event: ChatMemberUpdated):
    if event.chat.type in ("group", "supergroup"):
        if event.new_chat_member.status in ("left", "kicked"):
            db.forget_chat(event.chat.id)
        else:
            db.touch_chat(event.chat.id, event.chat.title or "")


# ---------------------------------------------------------------- старт и меню
@router.message(CommandStart())
async def cmd_start(msg: Message, command: CommandObject, state: FSMContext, bot: Bot):
    await state.clear()
    arg = command.args or ""
    if not arg.startswith("join_"):
        return await msg.answer(MENU_TEXT, reply_markup=MENU)
    game = db.game_by_code(arg[5:])
    if not game:
        return await msg.answer("Игра по этой ссылке не найдена — возможно, её удалили.", reply_markup=MENU)
    if db.player(game["id"], msg.from_user.id) or game["owner_id"] == msg.from_user.id:
        return await show_card(bot, msg.chat.id, game, msg.from_user.id)
    if game["drawn"]:
        return await msg.answer("В этой игре жеребьёвка уже прошла, присоединиться нельзя.", reply_markup=MENU)
    await msg.answer(
        f"Вас приглашают в игру «Тайный Санта»:\n\n{game_info(game)}\nУчастников: {len(db.players(game['id']))}",
        reply_markup=kb([("🎅 Участвовать", f"join:{game['id']}")]),
    )


@router.message(Command("cancel"))
async def cmd_cancel(msg: Message, state: FSMContext):
    await state.clear()
    await msg.answer("Отменено.", reply_markup=MENU)


@router.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await cb.message.answer(MENU_TEXT, reply_markup=MENU)
    await cb.answer()


@router.callback_query(F.data == "my")
async def cb_my(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    games = db.games_of(cb.from_user.id)
    if not games:
        await cb.message.answer("У вас пока нет игр.", reply_markup=MENU)
    else:
        rows = [[(("👑 " if g["owner_id"] == cb.from_user.id else "🎁 ") + g["title"][:40], f"g:{g['id']}")] for g in games]
        await cb.message.answer("Ваши игры:", reply_markup=kb(*rows, [("🎁 Создать игру", "new")]))
    await cb.answer()


@router.callback_query(F.data.startswith("g:"))
async def cb_game(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    if game := await access(cb, member_only=True):
        await show_card(bot, cb.message.chat.id, game, cb.from_user.id)
        await cb.answer()


# ---------------------------------------------------------------- создание игры
@router.callback_query(F.data == "new")
async def cb_new(cb: CallbackQuery, state: FSMContext):
    await state.set_state(NewGame.title)
    await cb.message.answer("Как назовём игру? Например: «Новый год в офисе».\n\n/cancel — отмена")
    await cb.answer()


@router.message(NewGame.title, F.text)
async def new_title(msg: Message, state: FSMContext):
    await state.update_data(title=msg.text.strip()[:100])
    await state.set_state(NewGame.price_from)
    await msg.answer("Минимальная цена подарка в рублях? Например: 1000.", reply_markup=SKIP)


async def ask_price_to(msg: Message, state: FSMContext, price_from: int | None):
    await state.update_data(price_from=price_from or None)
    await state.set_state(NewGame.price_to)
    await msg.answer("Максимальная цена подарка в рублях? Например: 3000.", reply_markup=SKIP)


@router.message(NewGame.price_from, F.text)
async def new_price_from(msg: Message, state: FSMContext):
    value = parse_int(msg.text)
    if value is None:
        return await msg.answer("Напишите цену числом, например: 1000.", reply_markup=SKIP)
    await ask_price_to(msg, state, value)


@router.callback_query(NewGame.price_from, F.data == "skip")
async def new_price_from_skip(cb: CallbackQuery, state: FSMContext):
    await ask_price_to(cb.message, state, None)
    await cb.answer()


async def ask_date(msg: Message, state: FSMContext, price_to: int | None):
    await state.update_data(price_to=price_to or None)
    await state.set_state(NewGame.date)
    await msg.answer("Когда обмениваемся подарками? Например: «28 декабря».", reply_markup=SKIP)


@router.message(NewGame.price_to, F.text)
async def new_price_to(msg: Message, state: FSMContext):
    value = parse_int(msg.text)
    low = (await state.get_data()).get("price_from")
    if value is None:
        return await msg.answer("Напишите цену числом, например: 3000.", reply_markup=SKIP)
    if low and value and value < low:
        return await msg.answer(f"Максимальная цена не может быть меньше минимальной ({low} ₽). Напишите другое число.", reply_markup=SKIP)
    await ask_date(msg, state, value)


@router.callback_query(NewGame.price_to, F.data == "skip")
async def new_price_to_skip(cb: CallbackQuery, state: FSMContext):
    await ask_date(cb.message, state, None)
    await cb.answer()


async def finish_new(bot: Bot, chat_id: int, user_id: int, state: FSMContext, date: str):
    data = await state.get_data()
    await state.clear()
    gid = db.create_game(user_id, data["title"], data.get("price_from"), data.get("price_to"), date)
    game = db.game(gid)
    await bot.send_message(
        chat_id,
        f"Игра создана!\n\n{game_info(game)}\n\nОтправьте эту ссылку участникам:\n{await invite_link(bot, game)}\n\n"
        "Сейчас вступить может любой, у кого есть ссылка. Чтобы пускать только активных участников чата, "
        "откройте «Условия участия».\n\nВы сами участвуете?",
        reply_markup=kb([("🎅 Да, участвую", f"join:{gid}")], [("Нет, только организую", f"g:{gid}")],
                        [("💬 Условия участия", f"chat:{gid}")]),
        disable_web_page_preview=True,
    )


@router.message(NewGame.date, F.text)
async def new_date(msg: Message, state: FSMContext, bot: Bot):
    await finish_new(bot, msg.chat.id, msg.from_user.id, state, msg.text.strip()[:100])


@router.callback_query(NewGame.date, F.data == "skip")
async def new_date_skip(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await finish_new(bot, cb.message.chat.id, cb.from_user.id, state, "")
    await cb.answer()


# ---------------------------------------------------------------- анкета участника
@router.callback_query(F.data.startswith(("join:", "prof:")))
async def cb_profile(cb: CallbackQuery, state: FSMContext, bot: Bot):
    game = await access(cb)
    if not game:
        return
    me = db.player(game["id"], cb.from_user.id)
    if not me and game["drawn"]:
        return await cb.answer("Жеребьёвка уже прошла, присоединиться нельзя.", show_alert=True)
    if not me and (problem := await check_conditions(bot, game, cb.from_user.id)):
        await cb.message.answer(problem)
        return await cb.answer()
    await state.set_state(Profile.name)
    await state.update_data(game_id=game["id"])
    current = me["name"] if me else cb.from_user.full_name
    await cb.message.answer(
        "Как вас подписать для остальных участников? Напишите имя или оставьте текущее.",
        reply_markup=kb([(f"Оставить: {current[:40]}", "keepname")]),
    )
    await cb.answer()


async def ask_wishes(msg: Message, state: FSMContext, name: str, editing: bool):
    await state.update_data(name=name)
    await state.set_state(Profile.wishes)
    rows = [[("🤷 Нет пожеланий", "nowish")]]
    if editing:
        rows.append([("Оставить как есть", "keep")])
    await msg.answer(
        "Напишите письмо Санте: что хотели бы получить, размеры, что точно не дарить. "
        "Ссылки на вишлист тоже можно.\n\nЕсли пожеланий нет — нажмите кнопку и выберите вид подарка.",
        reply_markup=kb(*rows),
    )


@router.message(Profile.name, F.text)
async def prof_name(msg: Message, state: FSMContext):
    data = await state.get_data()
    await ask_wishes(msg, state, msg.text.strip()[:60], bool(db.player(data["game_id"], msg.from_user.id)))


@router.callback_query(Profile.name, F.data == "keepname")
async def prof_keepname(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    me = db.player(data["game_id"], cb.from_user.id)
    await ask_wishes(cb.message, state, me["name"] if me else cb.from_user.full_name[:60], bool(me))
    await cb.answer()


async def ask_pvz(msg: Message, state: FSMContext, user_id: int, required: bool = False):
    data = await state.get_data()
    me = db.player(data["game_id"], user_id)
    await state.set_state(Profile.pvz)
    rows = []
    if me and me["pvz"]:
        rows.append([(f"Оставить: {me['pvz'][:35]}", "keep")])
    if not required:
        rows.append([("Пропустить", "skip")])
    await msg.answer(PVZ_PROMPT, reply_markup=kb(*rows) if rows else None)


@router.message(Profile.wishes, F.text)
async def prof_wishes(msg: Message, state: FSMContext):
    await state.update_data(wishes=msg.text.strip()[:1500], gift_type="", gift_details="")
    await ask_pvz(msg, state, msg.from_user.id)


@router.callback_query(Profile.wishes, F.data == "keep")
async def prof_wishes_keep(cb: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    me = db.player(data["game_id"], cb.from_user.id)
    if me:
        await state.update_data(wishes=me["wishes"], gift_type=me["gift_type"], gift_details=me["gift_details"])
    if me and me["gift_type"] in DETAILS_PROMPT:  # NFT и деньги — ПВЗ не нужен
        await save_profile(bot, cb.message.chat.id, cb.from_user.id, state, "")
    else:
        await ask_pvz(cb.message, state, cb.from_user.id, required=bool(me and me["gift_type"] == "pvz"))
    await cb.answer()


@router.callback_query(Profile.wishes, F.data == "nowish")
async def prof_nowish(cb: CallbackQuery, state: FSMContext):
    await state.set_state(Profile.gift)
    await cb.message.answer("Тогда выберите, что вам подарить:",
                            reply_markup=kb(*[[(label, f"gt:{key}")] for key, label in GIFT_TYPES.items()]))
    await cb.answer()


@router.callback_query(Profile.gift, F.data.startswith("gt:"))
async def prof_gift(cb: CallbackQuery, state: FSMContext):
    key = cb.data[3:]
    if key not in GIFT_TYPES:
        return await cb.answer()
    await state.update_data(wishes="", gift_type=key, gift_details="")
    if key == "pvz":
        await ask_pvz(cb.message, state, cb.from_user.id, required=True)
    else:
        await state.set_state(Profile.details)
        await cb.message.answer(DETAILS_PROMPT[key])
    await cb.answer()


@router.message(Profile.details, F.text)
async def prof_details(msg: Message, state: FSMContext, bot: Bot):
    await state.update_data(gift_details=msg.text.strip()[:300])
    await save_profile(bot, msg.chat.id, msg.from_user.id, state, "")


@router.message(Profile.pvz, F.text)
async def prof_pvz(msg: Message, state: FSMContext, bot: Bot):
    await save_profile(bot, msg.chat.id, msg.from_user.id, state, msg.text.strip()[:400])


@router.callback_query(Profile.pvz, F.data.in_({"skip", "keep"}))
async def prof_pvz_button(cb: CallbackQuery, state: FSMContext, bot: Bot):
    data = await state.get_data()
    me = db.player(data["game_id"], cb.from_user.id)
    pvz = me["pvz"] if (cb.data == "keep" and me) else ""
    if not pvz and data.get("gift_type") == "pvz":
        return await cb.answer("Для доставки нужен адрес ПВЗ — напишите его сообщением.", show_alert=True)
    await save_profile(bot, cb.message.chat.id, cb.from_user.id, state, pvz)
    await cb.answer()


async def save_profile(bot: Bot, chat_id: int, user_id: int, state: FSMContext, pvz: str):
    data = await state.get_data()
    await state.clear()
    game = db.game(data["game_id"])
    if not game:
        return await bot.send_message(chat_id, "Игра уже удалена.", reply_markup=MENU)
    before = db.player(game["id"], user_id)
    if not before and game["drawn"]:
        return await bot.send_message(chat_id, "Жеребьёвка уже прошла, присоединиться нельзя.", reply_markup=MENU)
    old = gift_text(before) if before else ""
    db.save_player(game["id"], user_id, data["name"], data.get("wishes", ""),
                   data.get("gift_type", ""), data.get("gift_details", ""), pvz)
    new = gift_text(db.player(game["id"], user_id))
    await bot.send_message(chat_id, "Анкета сохранена ✅")
    if not before and game["owner_id"] != user_id:
        await notify(bot, game["owner_id"],
                     f"🎅 В игру «{esc(game['title'])}» вступил(а) <b>{esc(data['name'])}</b>. "
                     f"Участников: {len(db.players(game['id']))}.")
    if before and game["drawn"] and new != old:
        if santa := db.santa_of(game["id"], user_id):
            await notify(bot, santa["user_id"],
                         f"✏️ Ваш подопечный <b>{esc(data['name'])}</b> обновил анкету "
                         f"(игра «{esc(game['title'])}»):\n\n{new}")
    await show_card(bot, chat_id, game, user_id)


@router.callback_query(F.data.startswith("leave:"))
async def cb_leave(cb: CallbackQuery, bot: Bot):
    game = await access(cb, member_only=True)
    if not game:
        return
    if game["drawn"]:
        return await cb.answer("После жеребьёвки выйти нельзя — напишите организатору.", show_alert=True)
    me = db.player(game["id"], cb.from_user.id)
    if me:
        db.remove_player(game["id"], cb.from_user.id)
        if game["owner_id"] != cb.from_user.id:
            await notify(bot, game["owner_id"], f"🚪 {esc(me['name'])} вышел(а) из игры «{esc(game['title'])}».")
    await cb.message.answer("Вы вышли из игры.", reply_markup=MENU)
    await cb.answer()


# ---------------------------------------------------------------- организатор: участники
@router.callback_query(F.data.startswith("plist:"))
async def cb_plist(cb: CallbackQuery):
    game = await access(cb, owner_only=True)
    if not game:
        return
    gid = game["id"]
    players = db.players(gid)
    lines, rows = [f"👥 Участники игры «{esc(game['title'])}» — {len(players)}:\n"], []
    for p in players:
        if game["drawn"]:
            mark = ("📦 отправил" if p["sent"] else "⏳ готовит") + (", 🎉 получил свой" if p["received"] else "")
        else:
            mark = "✅ анкета заполнена" if filled(p) else "⚠️ без пожеланий"
            if p["user_id"] != game["owner_id"]:
                rows.append([(f"Исключить: {p['name'][:30]}", f"kick:{gid}:{p['user_id']}")])
        lines.append(f"• {esc(p['name'])} — {mark}")
    if not players:
        lines.append("пока никого")
    await cb.message.answer("\n".join(lines), reply_markup=kb(*rows, [("⬅️ К игре", f"g:{gid}")]))
    await cb.answer()


@router.callback_query(F.data.startswith("kick:"))
async def cb_kick(cb: CallbackQuery, bot: Bot):
    game = await access(cb, owner_only=True)
    if not game:
        return
    if game["drawn"]:
        return await cb.answer("После жеребьёвки состав менять нельзя.", show_alert=True)
    uid = int(cb.data.split(":")[2])
    if p := db.player(game["id"], uid):
        db.remove_player(game["id"], uid)
        await notify(bot, uid, f"Организатор исключил вас из игры «{esc(game['title'])}».")
        await cb.message.answer(f"{esc(p['name'])} исключён(а).", reply_markup=kb([("👥 Участники", f"plist:{game['id']}")]))
    await cb.answer()


# ---------------------------------------------------------------- организатор: исключения
@router.callback_query(F.data.startswith("excl:"))
async def cb_excl(cb: CallbackQuery):
    game = await access(cb, owner_only=True)
    if not game:
        return
    gid = game["id"]
    names = {p["user_id"]: p["name"] for p in db.players(gid)}
    lines = ["🚫 <b>Исключения</b> — пары, которые не должны выпасть друг другу (например, супруги).\n"]
    rows = []
    for a, b in db.exclusions(gid):
        if a in names and b in names:
            lines.append(f"• {esc(names[a])} ✕ {esc(names[b])}")
            rows.append([(f"Убрать: {names[a][:14]} ✕ {names[b][:14]}", f"exd:{gid}:{a}:{b}")])
    if not rows:
        lines.append("пока нет")
    rows.append([("➕ Добавить", f"exa:{gid}")])
    rows.append([("⬅️ К игре", f"g:{gid}")])
    await cb.message.answer("\n".join(lines), reply_markup=kb(*rows))
    await cb.answer()


@router.callback_query(F.data.startswith(("exa:", "exb:")))
async def cb_excl_pick(cb: CallbackQuery):
    game = await access(cb, owner_only=True)
    if not game:
        return
    gid, parts = game["id"], cb.data.split(":")
    first = int(parts[2]) if parts[0] == "exb" else None
    players = [p for p in db.players(gid) if p["user_id"] != first]
    if len(players) < (1 if first else 2):
        return await cb.answer("Сначала должны вступить хотя бы двое участников.", show_alert=True)
    rows = [[(p["name"][:40], f"exc:{gid}:{first}:{p['user_id']}" if first else f"exb:{gid}:{p['user_id']}")] for p in players]
    await cb.message.answer("Кто не должен выпасть этому участнику?" if first else "Выберите первого участника пары:",
                            reply_markup=kb(*rows, [("Отмена", f"excl:{gid}")]))
    await cb.answer()


@router.callback_query(F.data.startswith(("exc:", "exd:")))
async def cb_excl_change(cb: CallbackQuery):
    game = await access(cb, owner_only=True)
    if not game:
        return
    if game["drawn"]:
        return await cb.answer("Жеребьёвка уже прошла.", show_alert=True)
    action, _, a, b = cb.data.split(":")
    (db.add_exclusion if action == "exc" else db.del_exclusion)(game["id"], int(a), int(b))
    await cb.message.answer("Готово.", reply_markup=kb([("🚫 Исключения", f"excl:{game['id']}")], [("⬅️ К игре", f"g:{game['id']}")]))
    await cb.answer()


# ---------------------------------------------------------------- организатор: настройки и удаление
FIELDS = {
    "title": "название",
    "date": "дату обмена",
    "rules": "правила",
    "price_from": "минимальную цену подарка в рублях (0 — убрать)",
    "price_to": "максимальную цену подарка в рублях (0 — убрать)",
    "min_msgs": "минимум сообщений в чате (0 — не проверять)",
    "min_days": "минимум дней в чате (0 — не проверять)",
}
NUMERIC = {"price_from", "price_to", "min_msgs", "min_days"}


@router.callback_query(F.data.startswith("edit:"))
async def cb_edit(cb: CallbackQuery):
    if game := await access(cb, owner_only=True):
        gid = game["id"]
        await cb.message.answer("Что изменить?", reply_markup=kb(
            [("Название", f"ed:{gid}:title"), ("Дата обмена", f"ed:{gid}:date")],
            [("Цена от", f"ed:{gid}:price_from"), ("Цена до", f"ed:{gid}:price_to")],
            [("Правила", f"ed:{gid}:rules"), ("💬 Условия участия", f"chat:{gid}")],
            [("⬅️ К игре", f"g:{gid}")]))
        await cb.answer()


@router.callback_query(F.data.startswith("ed:"))
async def cb_edit_field(cb: CallbackQuery, state: FSMContext):
    if game := await access(cb, owner_only=True):
        field = cb.data.split(":")[2]
        if field not in FIELDS:
            return await cb.answer()
        await state.set_state(EditGame.value)
        await state.update_data(game_id=game["id"], field=field)
        await cb.message.answer(f"Пришлите новое значение: {FIELDS[field]}.\n\n/cancel — отмена")
        await cb.answer()


@router.message(EditGame.value, F.text)
async def edit_value(msg: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    field = data["field"]
    game = db.game(data["game_id"])
    if not game or game["owner_id"] != msg.from_user.id:
        await state.clear()
        return await msg.answer("Игра не найдена.", reply_markup=MENU)
    if field in NUMERIC:
        value = parse_int(msg.text)
        if value is None:
            return await msg.answer("Нужно число. Попробуйте ещё раз или /cancel.")
        if field.startswith("price"):
            low = value if field == "price_from" else game["price_from"]
            high = value if field == "price_to" else game["price_to"]
            if low and high and low > high:
                return await msg.answer("Минимальная цена не может быть больше максимальной. Попробуйте ещё раз или /cancel.")
            value = value or None
    else:
        value = msg.text.strip()[:500 if field == "rules" else 100]
    await state.clear()
    db.set_game_field(game["id"], field, value)
    await msg.answer("Сохранено ✅")
    if field in ("min_msgs", "min_days"):
        await show_conditions(bot, msg.chat.id, db.game(game["id"]))
    else:
        await show_card(bot, msg.chat.id, db.game(game["id"]), msg.from_user.id)


# ---------------------------------------------------------------- организатор: чат и условия участия
CHAT_HOWTO = (
    "Чтобы чат появился в списке:\n"
    "1. Добавьте меня в этот чат.\n"
    "2. Сделайте меня администратором (права можно не давать) — иначе я не вижу сообщения и не могу их считать.\n"
    "3. Напишите в чате любое сообщение и вернитесь сюда."
)


async def show_conditions(bot: Bot, chat_id: int, game):
    gid = game["id"]
    if game["chat_id"]:
        text = (f"💬 <b>Условия участия</b>\n\nЧат: «{esc(game['chat_title'])}»\n"
                f"Минимум сообщений в чате: {game['min_msgs']}\nМинимум дней в чате: {game['min_days']}\n\n"
                "Вступить смогут только участники этого чата, которые подходят под условия. "
                "На организатора условия не действуют.")
        rows = [[(f"Сообщений: {game['min_msgs']}", f"ed:{gid}:min_msgs"), (f"Дней: {game['min_days']}", f"ed:{gid}:min_days")],
                [("Сменить чат", f"chats:{gid}"), ("Отвязать чат", f"setchat:{gid}:0")]]
    else:
        text = ("💬 <b>Условия участия</b>\n\nЧат не выбран — вступить может любой, у кого есть ссылка.\n\n"
                "Выберите чат, и в игру попадут только его участники: по умолчанию от 50 сообщений и от 7 дней в чате "
                "(оба числа можно поменять).")
        rows = [[("Выбрать чат", f"chats:{gid}")]]
    await bot.send_message(chat_id, text, reply_markup=kb(*rows, [("⬅️ К игре", f"g:{gid}")]))


@router.callback_query(F.data.startswith("chat:"))
async def cb_conditions(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await state.clear()
    if game := await access(cb, owner_only=True):
        await show_conditions(bot, cb.message.chat.id, game)
        await cb.answer()


@router.callback_query(F.data.startswith("chats:"))
async def cb_chats(cb: CallbackQuery, bot: Bot):
    game = await access(cb, owner_only=True)
    if not game:
        return
    gid, rows = game["id"], []
    for c in db.chats():
        if await is_member(bot, c["chat_id"], cb.from_user.id):
            rows.append([((c["title"] or str(c["chat_id"]))[:40], f"setchat:{gid}:{c['chat_id']}")])
    text = ("Выберите чат.\n\nНужного нет в списке? " if rows else "Я пока не вижу ни одного вашего чата.\n\n") + CHAT_HOWTO
    await cb.message.answer(text, reply_markup=kb(*rows, [("🔄 Обновить список", f"chats:{gid}")], [("⬅️ Назад", f"chat:{gid}")]))
    await cb.answer()


@router.callback_query(F.data.startswith("setchat:"))
async def cb_set_chat(cb: CallbackQuery, bot: Bot):
    game = await access(cb, owner_only=True)
    if not game:
        return
    chat_id = int(cb.data.split(":")[2])
    if chat_id == 0:
        db.set_game_chat(game["id"], 0, "")
    else:
        chat = next((c for c in db.chats() if c["chat_id"] == chat_id), None)
        if not chat or not await is_member(bot, chat_id, cb.from_user.id):
            return await cb.answer("Этот чат недоступен: я в нём не состою или вы не его участник.", show_alert=True)
        db.set_game_chat(game["id"], chat_id, chat["title"] or str(chat_id))
    await show_conditions(bot, cb.message.chat.id, db.game(game["id"]))
    await cb.answer()


@router.callback_query(F.data.startswith("del:"))
async def cb_del(cb: CallbackQuery):
    if game := await access(cb, owner_only=True):
        await cb.message.answer(f"Удалить игру «{esc(game['title'])}» безвозвратно?",
                                reply_markup=kb([("🗑 Да, удалить", f"delok:{game['id']}")], [("Отмена", f"g:{game['id']}")]))
        await cb.answer()


@router.callback_query(F.data.startswith("delok:"))
async def cb_del_ok(cb: CallbackQuery, bot: Bot):
    if game := await access(cb, owner_only=True):
        for p in db.players(game["id"]):
            if p["user_id"] != cb.from_user.id:
                await notify(bot, p["user_id"], f"Организатор удалил игру «{esc(game['title'])}».")
        db.delete_game(game["id"])
        await cb.message.answer("Игра удалена.", reply_markup=MENU)
        await cb.answer()


# ---------------------------------------------------------------- жеребьёвка
@router.callback_query(F.data.startswith("draw:"))
async def cb_draw(cb: CallbackQuery):
    game = await access(cb, owner_only=True)
    if not game:
        return
    if game["drawn"]:
        return await cb.answer("Жеребьёвка уже проведена.", show_alert=True)
    players = db.players(game["id"])
    if len(players) < MIN_PLAYERS:
        return await cb.answer(f"Нужно минимум {MIN_PLAYERS} участника, сейчас {len(players)}.", show_alert=True)
    empty = [p["name"] for p in players if not filled(p)]
    warn = f"\n\n⚠️ Без пожеланий: {esc(', '.join(empty))}." if empty else ""
    await cb.message.answer(
        f"Провести жеребьёвку для {len(players)} участников? После неё новые участники вступить не смогут, "
        f"а состав изменить будет нельзя.{warn}",
        reply_markup=kb([("🎲 Да, провести", f"drawok:{game['id']}")], [("Отмена", f"g:{game['id']}")]))
    await cb.answer()


@router.callback_query(F.data.startswith("drawok:"))
async def cb_draw_ok(cb: CallbackQuery, bot: Bot):
    game = await access(cb, owner_only=True)
    if not game:
        return
    gid = game["id"]
    if game["drawn"]:
        return await cb.answer("Жеребьёвка уже проведена.", show_alert=True)
    if len(db.players(gid)) < MIN_PLAYERS:
        return await cb.answer(f"Нужно минимум {MIN_PLAYERS} участника.", show_alert=True)
    if not db.draw(gid):
        return await cb.answer("С такими исключениями распределить подарки невозможно — уберите часть исключений.", show_alert=True)
    await cb.answer("Готово!")
    failed = []
    for p in db.players(gid):
        target = db.player(gid, p["target_id"])
        ok = await notify(
            bot, p["user_id"],
            f"🎲 Жеребьёвка в игре «{esc(game['title'])}» проведена!\n\n"
            f"🎯 Вы — Тайный Санта для: <b>{esc(target['name'])}</b>\n"
            f"{gift_text(target)}"
            + (f"\nЦена подарка: {price_text(game)}" if price_text(game) else "")
            + (f"\nДата обмена: {esc(game['date'])}" if game["date"] else ""),
            kb([("Открыть игру", f"g:{gid}")]))
        if not ok:
            failed.append(p["name"])
    note = f"\n\n⚠️ Не удалось написать: {esc(', '.join(failed))} — пусть откроют бота и нажмут /start." if failed else ""
    await cb.message.answer(f"Жеребьёвка проведена, участники получили своих подопечных ✅{note}",
                            reply_markup=kb([("Открыть игру", f"g:{gid}")]))


@router.callback_query(F.data.startswith("pairs:"))
async def cb_pairs(cb: CallbackQuery):
    if game := await access(cb, owner_only=True):
        await cb.message.answer("Показать, кто кому дарит? Если вы сами участвуете, интрига для вас пропадёт.",
                                reply_markup=kb([("Показать", f"pairsok:{game['id']}")], [("Отмена", f"g:{game['id']}")]))
        await cb.answer()


@router.callback_query(F.data.startswith("pairsok:"))
async def cb_pairs_ok(cb: CallbackQuery):
    if game := await access(cb, owner_only=True):
        names = {p["user_id"]: p["name"] for p in db.players(game["id"])}
        lines = [f"{esc(p['name'])} → {esc(names.get(p['target_id'], '?'))}" for p in db.players(game["id"]) if p["target_id"]]
        await cb.message.answer("\n".join(lines) or "Жеребьёвка ещё не проведена.", reply_markup=kb([("⬅️ К игре", f"g:{game['id']}")]))
        await cb.answer()


@router.callback_query(F.data.startswith("remind:"))
async def cb_remind(cb: CallbackQuery, bot: Bot):
    game = await access(cb, owner_only=True)
    if not game:
        return
    gid, n = game["id"], 0
    for p in db.players(gid):
        if game["drawn"] and not p["sent"]:
            text = f"🔔 Напоминание: игра «{esc(game['title'])}»" + (f", обмен — {esc(game['date'])}" if game["date"] else "") + ". Подарок уже готов?"
        elif not game["drawn"] and not filled(p):
            text = f"🔔 Напоминание: заполните анкету в игре «{esc(game['title'])}» — скоро жеребьёвка."
        else:
            continue
        if p["user_id"] != cb.from_user.id:
            n += await notify(bot, p["user_id"], text, kb([("Открыть игру", f"g:{gid}")]))
    await cb.answer(f"Напоминание отправлено: {n}." if n else "Напоминать некому — у всех всё готово.", show_alert=True)


# ---------------------------------------------------------------- после жеребьёвки: анонимный чат и статусы
@router.callback_query(F.data.startswith(("msgt:", "msgs:")))
async def cb_anon(cb: CallbackQuery, state: FSMContext):
    game = await access(cb, member_only=True)
    if not game:
        return
    me = db.player(game["id"], cb.from_user.id)
    if not game["drawn"] or not me:
        return await cb.answer("Переписка откроется после жеребьёвки.", show_alert=True)
    to = "target" if cb.data.startswith("msgt") else "santa"
    await state.set_state(Anon.text)
    await state.update_data(game_id=game["id"], to=to)
    who = "подопечному — он не узнает, кто вы" if to == "target" else "своему Санте — вы не узнаете, кто он"
    await cb.message.answer(f"Пришлите одно сообщение {who}. Можно текст, фото или стикер.\n\n/cancel — отмена")
    await cb.answer()


@router.message(Anon.text)
async def anon_send(msg: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()
    gid = data["game_id"]
    game, me = db.game(gid), db.player(gid, msg.from_user.id)
    if not game or not me:
        return await msg.answer("Игра не найдена.", reply_markup=MENU)
    if data["to"] == "target":
        peer_id = me["target_id"]
        head, back = f"✉️ Вам пишет ваш Тайный Санта (игра «{esc(game['title'])}»):", ("Ответить Санте", f"msgs:{gid}")
    else:
        santa = db.santa_of(gid, msg.from_user.id)
        peer_id = santa["user_id"] if santa else None
        head, back = f"✉️ Вам пишет ваш подопечный <b>{esc(me['name'])}</b> (игра «{esc(game['title'])}»):", ("Ответить подопечному", f"msgt:{gid}")
    try:
        await bot.send_message(peer_id, head)
        await bot.copy_message(peer_id, msg.chat.id, msg.message_id, reply_markup=kb([back]))
        await msg.answer("Доставлено ✅", reply_markup=kb([("⬅️ К игре", f"g:{gid}")]))
    except Exception as e:
        logging.info("анонимное сообщение не доставлено: %s", e)
        await msg.answer("Не удалось доставить — похоже, адресат остановил бота.", reply_markup=kb([("⬅️ К игре", f"g:{gid}")]))


@router.callback_query(F.data.startswith(("sent:", "got:")))
async def cb_status(cb: CallbackQuery, bot: Bot):
    game = await access(cb, member_only=True)
    if not game:
        return
    gid = game["id"]
    me = db.player(gid, cb.from_user.id)
    if not game["drawn"] or not me:
        return await cb.answer("Сначала жеребьёвка.", show_alert=True)
    if cb.data.startswith("sent:"):
        db.mark(gid, cb.from_user.id, "sent")
        await notify(bot, me["target_id"], f"📦 Ваш Тайный Санта отправил подарок! (игра «{esc(game['title'])}»)",
                     kb([("🎉 Я получил подарок", f"got:{gid}")]))
    else:
        db.mark(gid, cb.from_user.id, "received")
        if santa := db.santa_of(gid, cb.from_user.id):
            await notify(bot, santa["user_id"], f"🎉 Ваш подопечный <b>{esc(me['name'])}</b> получил подарок! (игра «{esc(game['title'])}»)")
    await cb.answer("Отмечено ✅")
    await show_card(bot, cb.message.chat.id, game, cb.from_user.id)


# ---------------------------------------------------------------- всё остальное
@router.callback_query()
async def cb_unknown(cb: CallbackQuery):
    await cb.answer("Эта кнопка уже неактуальна — откройте меню: /start")


@router.message(F.chat.type == "private")
async def any_message(msg: Message):
    await msg.answer(MENU_TEXT, reply_markup=MENU)


# ---------------------------------------------------------------- запуск
def load_env(path=".env"):
    p = Path(path)
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


async def main():
    global db
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_env()
    token = os.environ.get("BOT_TOKEN")
    if not token:
        raise SystemExit("Нет BOT_TOKEN: скопируйте .env.example в .env и вставьте токен от @BotFather.")
    db_path = Path(os.environ.get("DB_PATH", "data/santa.db"))
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = DB(str(db_path), os.environ.get("STATS_DB", ""))
    bot = Bot(token, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
