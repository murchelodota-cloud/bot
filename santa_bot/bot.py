"""Telegram-бот «Тайный Санта».

Организатор создаёт игру (название, бюджет, дата обмена), зовёт участников по ссылке,
они заполняют пожелания, организатор проводит жеребьёвку — каждый получает своего подопечного.
После жеребьёвки: анонимная переписка Санта ↔ подопечный и отметки «отправил / получил».
"""
import asyncio
import html
import logging
import os
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from db import DB

MIN_PLAYERS = 3
router = Router()
db: DB = None  # создаётся в main()
esc = html.escape


# ---------------------------------------------------------------- состояния
class NewGame(StatesGroup):
    title = State()
    budget = State()
    date = State()


class Profile(StatesGroup):
    name = State()
    wishes = State()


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


def game_info(game) -> str:
    lines = [f"🎁 <b>{esc(game['title'])}</b>"]
    if game["budget"]:
        lines.append(f"Бюджет подарка: {esc(game['budget'])}")
    if game["date"]:
        lines.append(f"Дата обмена: {esc(game['date'])}")
    if game["rules"]:
        lines.append(f"Правила: {esc(game['rules'])}")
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
            text.append(f"\nВаши пожелания: {esc(me['wishes']) or 'не заполнены'}")
            rows.append([("✏️ Моя анкета", f"prof:{gid}"), ("🚪 Выйти", f"leave:{gid}")])
        else:
            rows.append([("🎅 Участвовать", f"join:{gid}")])
        if owner:
            rows.append([("👥 Участники", f"plist:{gid}"), ("🚫 Исключения", f"excl:{gid}")])
            rows.append([("🎲 Провести жеребьёвку", f"draw:{gid}")])
            rows.append([("🔔 Напомнить про пожелания", f"remind:{gid}")])
            rows.append([("⚙️ Настройки", f"edit:{gid}"), ("🗑 Удалить", f"del:{gid}")])
    else:
        text.append("Жеребьёвка проведена ✅")
        if me and me["target_id"]:
            target = db.player(gid, me["target_id"])
            text.append(f"\n🎯 Вы дарите подарок: <b>{esc(target['name'])}</b>")
            text.append(f"Пожелания: {esc(target['wishes']) or 'не указаны — спросите анонимно'}")
            rows.append([("✉️ Написать подопечному", f"msgt:{gid}")])
            rows.append([("✉️ Написать своему Санте", f"msgs:{gid}")])
            status = []
            if not me["sent"]:
                status.append(("📦 Я отправил подарок", f"sent:{gid}"))
            if not me["received"]:
                status.append(("🎉 Я получил подарок", f"got:{gid}"))
            rows.append(status)
            rows.append([("✏️ Мои пожелания", f"prof:{gid}")])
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
    await state.set_state(NewGame.budget)
    await msg.answer("Бюджет подарка? Например: «до 2000 ₽».", reply_markup=SKIP)


async def ask_date(msg: Message, state: FSMContext, budget: str):
    await state.update_data(budget=budget)
    await state.set_state(NewGame.date)
    await msg.answer("Когда обмениваемся подарками? Например: «28 декабря».", reply_markup=SKIP)


@router.message(NewGame.budget, F.text)
async def new_budget(msg: Message, state: FSMContext):
    await ask_date(msg, state, msg.text.strip()[:100])


@router.callback_query(NewGame.budget, F.data == "skip")
async def new_budget_skip(cb: CallbackQuery, state: FSMContext):
    await ask_date(cb.message, state, "")
    await cb.answer()


async def finish_new(bot: Bot, chat_id: int, user_id: int, state: FSMContext, date: str):
    data = await state.get_data()
    await state.clear()
    gid = db.create_game(user_id, data["title"], data.get("budget", ""), date)
    game = db.game(gid)
    await bot.send_message(
        chat_id,
        f"Игра создана!\n\n{game_info(game)}\n\nОтправьте эту ссылку участникам:\n{await invite_link(bot, game)}\n\n"
        "Вы сами участвуете?",
        reply_markup=kb([("🎅 Да, участвую", f"join:{gid}")], [("Нет, только организую", f"g:{gid}")]),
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
async def cb_profile(cb: CallbackQuery, state: FSMContext):
    game = await access(cb)
    if not game:
        return
    me = db.player(game["id"], cb.from_user.id)
    if not me and game["drawn"]:
        return await cb.answer("Жеребьёвка уже прошла, присоединиться нельзя.", show_alert=True)
    await state.set_state(Profile.name)
    await state.update_data(game_id=game["id"])
    current = me["name"] if me else cb.from_user.full_name
    await cb.message.answer(
        "Как вас подписать для остальных участников? Напишите имя или оставьте текущее.",
        reply_markup=kb([(f"Оставить: {current[:40]}", "keepname")]),
    )
    await cb.answer()


async def ask_wishes(msg: Message, state: FSMContext, name: str):
    await state.update_data(name=name)
    await state.set_state(Profile.wishes)
    await msg.answer(
        "Напишите письмо Санте: что хотели бы получить, размеры, что точно не дарить. "
        "Ссылки на вишлист тоже можно.",
        reply_markup=SKIP,
    )


@router.message(Profile.name, F.text)
async def prof_name(msg: Message, state: FSMContext):
    await ask_wishes(msg, state, msg.text.strip()[:60])


@router.callback_query(Profile.name, F.data == "keepname")
async def prof_keepname(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    me = db.player(data["game_id"], cb.from_user.id)
    await ask_wishes(cb.message, state, me["name"] if me else cb.from_user.full_name[:60])
    await cb.answer()


async def save_profile(bot: Bot, chat_id: int, user_id: int, state: FSMContext, wishes: str | None):
    data = await state.get_data()
    await state.clear()
    game = db.game(data["game_id"])
    if not game:
        return await bot.send_message(chat_id, "Игра уже удалена.", reply_markup=MENU)
    before = db.player(game["id"], user_id)
    if not before and game["drawn"]:
        return await bot.send_message(chat_id, "Жеребьёвка уже прошла, присоединиться нельзя.", reply_markup=MENU)
    if wishes is None:  # «Пропустить» — старые пожелания не трогаем
        wishes = before["wishes"] if before else ""
    db.save_player(game["id"], user_id, data["name"], wishes)
    await bot.send_message(chat_id, "Анкета сохранена ✅")
    if not before and game["owner_id"] != user_id:
        await notify(bot, game["owner_id"],
                     f"🎅 В игру «{esc(game['title'])}» вступил(а) <b>{esc(data['name'])}</b>. "
                     f"Участников: {len(db.players(game['id']))}.")
    if before and game["drawn"] and wishes != before["wishes"]:
        if santa := db.santa_of(game["id"], user_id):
            await notify(bot, santa["user_id"],
                         f"✏️ Ваш подопечный <b>{esc(data['name'])}</b> обновил пожелания "
                         f"(игра «{esc(game['title'])}»):\n\n{esc(wishes) or 'пусто'}")
    await show_card(bot, chat_id, game, user_id)


@router.message(Profile.wishes, F.text)
async def prof_wishes(msg: Message, state: FSMContext, bot: Bot):
    await save_profile(bot, msg.chat.id, msg.from_user.id, state, msg.text.strip()[:1500])


@router.callback_query(Profile.wishes, F.data == "skip")
async def prof_wishes_skip(cb: CallbackQuery, state: FSMContext, bot: Bot):
    await save_profile(bot, cb.message.chat.id, cb.from_user.id, state, None)
    await cb.answer()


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
            mark = "✅ пожелания есть" if p["wishes"] else "⚠️ без пожеланий"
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
FIELDS = {"title": "название", "budget": "бюджет", "date": "дату обмена", "rules": "правила"}


@router.callback_query(F.data.startswith("edit:"))
async def cb_edit(cb: CallbackQuery):
    if game := await access(cb, owner_only=True):
        gid = game["id"]
        await cb.message.answer("Что изменить?", reply_markup=kb(
            [("Название", f"ed:{gid}:title"), ("Бюджет", f"ed:{gid}:budget")],
            [("Дата обмена", f"ed:{gid}:date"), ("Правила", f"ed:{gid}:rules")],
            [("⬅️ К игре", f"g:{gid}")]))
        await cb.answer()


@router.callback_query(F.data.startswith("ed:"))
async def cb_edit_field(cb: CallbackQuery, state: FSMContext):
    if game := await access(cb, owner_only=True):
        field = cb.data.split(":")[2]
        await state.set_state(EditGame.value)
        await state.update_data(game_id=game["id"], field=field)
        await cb.message.answer(f"Пришлите новое значение: {FIELDS[field]}.\n\n/cancel — отмена")
        await cb.answer()


@router.message(EditGame.value, F.text)
async def edit_value(msg: Message, state: FSMContext, bot: Bot):
    data = await state.get_data()
    await state.clear()
    game = db.game(data["game_id"])
    if not game or game["owner_id"] != msg.from_user.id:
        return await msg.answer("Игра не найдена.", reply_markup=MENU)
    db.set_game_field(game["id"], data["field"], msg.text.strip()[:500 if data["field"] == "rules" else 100])
    await msg.answer("Сохранено ✅")
    await show_card(bot, msg.chat.id, db.game(game["id"]), msg.from_user.id)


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
    empty = [p["name"] for p in players if not p["wishes"]]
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
            f"Пожелания: {esc(target['wishes']) or 'не указаны — можно спросить анонимно'}"
            + (f"\nБюджет: {esc(game['budget'])}" if game["budget"] else "")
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
        elif not game["drawn"] and not p["wishes"]:
            text = f"🔔 Напоминание: заполните пожелания в игре «{esc(game['title'])}» — скоро жеребьёвка."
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
    db = DB(str(db_path))
    bot = Bot(token, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher()
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
