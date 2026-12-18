# -*- coding: utf-8 -*-
"""Telegram-бот студии «alisabennson» (Серпухов, ул. Советская, 43).
Прайс + запись. Заявки уходят админу и пишутся в bookings.json."""

import html
import json
import logging
import os
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

import store

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "vendor"))
sys.path.insert(0, str(BASE / "vendor2"))

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ExtBot,
    MessageHandler,
    filters,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(BASE / "bot.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("bot")

CFG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
SVC = json.loads((BASE / "services.json").read_text(encoding="utf-8"))
CATS = SVC["categories"]
try:
    MAX_CFG = json.loads((BASE / "max_config.json").read_text(encoding="utf-8"))
except Exception:
    MAX_CFG = {}
if os.getenv("TG_BOT_TOKEN"):
    CFG["token"] = os.getenv("TG_BOT_TOKEN")
elif os.getenv("BOT_TOKEN"):
    CFG["token"] = os.getenv("BOT_TOKEN")
elif os.getenv("API_TOKEN"):
    CFG["token"] = os.getenv("API_TOKEN")
elif os.getenv("TELEGRAM_BOT_TOKEN"):
    CFG["token"] = os.getenv("TELEGRAM_BOT_TOKEN")
if os.getenv("MAX_BOT_TOKEN"):
    MAX_CFG["token"] = os.getenv("MAX_BOT_TOKEN")
elif os.getenv("MAX_TOKEN"):
    MAX_CFG["token"] = os.getenv("MAX_TOKEN")
MAX_BOT_URL = CFG.get("max_bot_url") or "https://max.ru/se1000011755_bot"

CAT_ICONS = ["🎁", "🎨", "🧖‍♀️", "💅", "👁", "⚡", "🎓"]

ADMIN_KBM = ReplyKeyboardMarkup(
    [
        ["📋 Записи", "📝 Ручные записи"],
        ["🗑 Удалить запись", "📦 Прочее"],
    ],
    resize_keyboard=True,
)

ADMIN_MORE_KBM = ReplyKeyboardMarkup(
    [
        ["📊 Статистика", "📤 Excel"],
        ["📢 Рассылка", "📇 Кто заходил"],
        ["🧹 Чистка /67", "👁 Взгляд клиента"],
        ["◀ Назад"],
    ],
    resize_keyboard=True,
)


def cat_label(i: int) -> str:
    icon = CAT_ICONS[i] if i < len(CAT_ICONS) else "💠"
    return f"{icon} {CATS[i]['name']}"

BOOKINGS_FILE = BASE / "bookings.json"
if not BOOKINGS_FILE.exists():
    BOOKINGS_FILE.write_text("[]", encoding="utf-8")

USERS_FILE = BASE / "users.json"
if not USERS_FILE.exists():
    USERS_FILE.write_text("{}", encoding="utf-8")

WD = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня",
          "июля", "августа", "сентября", "октября", "ноября", "декабря"]

MONTHS_GEN = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля", 5: "мая", 6: "июня",
    7: "июля", 8: "августа", 9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}

states = {}  # chat_id -> dict


def dur_minutes(s: str) -> int:
    """«1 ч 30 мин» / «55 мин» / «2 ч» -> минуты."""
    total = 0
    mh = re.search(r"(\d+)\s*ч", s or "")
    mm = re.search(r"(\d+)\s*мин", s or "")
    if mh:
        total += int(mh.group(1)) * 60
    if mm:
        total += int(mm.group(1))
    return total or 60


def load_bookings() -> list:
    return store.load_bookings()


def load_users() -> dict:
    return store.load_users()


def save_users(data: dict):
    store.save_users(data)


def track_user(update: Update):
    """Записывает, кто заходил в бота (для /log)."""
    u = update.effective_user
    if not u:
        return
    data = load_users()
    key = str(u.id)
    now = datetime.now().isoformat(timespec="seconds")
    if key in data:
        data[key].update({
            "username": u.username,
            "first_name": u.first_name,
            "last_name": u.last_name,
            "last_seen": now,
        })
        data[key]["msgs"] = data[key].get("msgs", 0) + 1
    else:
        data[key] = {
            "chat_id": u.id,
            "username": u.username,
            "first_name": u.first_name,
            "last_name": u.last_name,
            "first_seen": now,
            "last_seen": now,
            "msgs": 1,
        }
    save_users(data)


def occupied_ranges(d: date) -> list:
    """Занятые интервалы (start_min, end_min) на дату d."""
    out = []
    for b in load_bookings():
        if b.get("status") == "cancelled":
            continue
        if b.get("date") != d.isoformat():
            continue
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", (b.get("time") or "").strip())
        if not m:
            continue
        start = int(m.group(1)) * 60 + int(m.group(2))
        out.append((start, start + dur_minutes(b.get("duration", ""))))
    return out


def slot_free(d: date, slot: str, dur_min: int) -> bool:
    """Свободно ли время slot (ЧЧ:ММ) под услугу длительностью dur_min."""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", (slot or "").strip())
    if not m:
        return False
    start = int(m.group(1)) * 60 + int(m.group(2))
    end = start + dur_min
    for s, e in occupied_ranges(d):
        if start < e and s < end:
            return False
    return True


def save_cfg():
    (BASE / "config.json").write_text(
        json.dumps(CFG, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def admin_ids() -> list:
    ids = CFG.get("admin_chat_ids") or []
    legacy = CFG.get("admin_chat_id")
    if legacy and int(legacy) not in ids:
        ids = list(ids) + [int(legacy)]
    return [int(x) for x in ids if x]


def is_admin(cid: int) -> bool:
    return cid in admin_ids()


def fmt_date(d: date) -> str:
    return f"{d.day:02d}.{d.month:02d} ({WD[d.weekday()]})"


def fmt_date_long(d: date) -> str:
    return f"{d.day} {MONTHS[d.month - 1]} ({WD[d.weekday()].lower()})"


# ---------------- клавиатуры ----------------

def main_menu_kb():
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💅 Прайс и услуги", callback_data="menu:price"),
            InlineKeyboardButton("📅 Записаться", callback_data="menu:book"),
        ],
        [
            InlineKeyboardButton("🎁 Акции", callback_data="cat:price:0"),
            InlineKeyboardButton("📍 Адрес и контакты", callback_data="menu:contacts"),
        ],
        [
            InlineKeyboardButton("💬 Мы в MAX", url=MAX_BOT_URL),
        ],
    ])


def cats_kb(mode: str):
    rows = [
        [InlineKeyboardButton(f"{cat_label(i)} »", callback_data=f"cat:{mode}:{i}")]
        for i, c in enumerate(CATS)
    ]
    rows.append([InlineKeyboardButton("◀ Назад", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


def services_kb(cat_i: int, mode: str):
    rows = []
    for j, s in enumerate(CATS[cat_i]["services"]):
        rows.append([InlineKeyboardButton(
            f"{s['name']} · {s['price']}",
            callback_data=f"svc:{mode}:{cat_i}:{j}",
        )])
    rows.append([InlineKeyboardButton("◀ Назад", callback_data=f"cats:{mode}")])
    return InlineKeyboardMarkup(rows)


def detail_kb(cat_i: int, svc_i: int, mode: str):
    rows = [
        [InlineKeyboardButton("📅 Записаться", callback_data=f"svc:book:{cat_i}:{svc_i}")],
        [InlineKeyboardButton("◀ Назад", callback_data=f"cat:{mode}:{cat_i}")],
    ]
    return InlineKeyboardMarkup(rows)


def calendar_kb():
    off = {int(x) for x in (CFG.get("days_off") or [])}
    days = []
    d = date.today() + timedelta(days=1)
    while len(days) < int(CFG.get("calendar_days", 14)):
        if d.weekday() not in off:
            days.append(d)
        d += timedelta(days=1)
    rows = []
    for i in range(0, len(days), 4):
        chunk = days[i:i + 4]
        rows.append([
            InlineKeyboardButton(
                f"{d.day:02d}.{d.month:02d} {WD[d.weekday()]}",
                callback_data=f"book:date:{d.isoformat()}",
            )
            for d in chunk
        ])
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="book:cancel")])
    return InlineKeyboardMarkup(rows)


def time_kb(d: date):
    start_h = int(CFG.get("work_start", 10))
    end_h = int(CFG.get("work_end", 20))
    slots = [f"{h:02d}:00" for h in range(start_h, end_h)]
    rows = []
    for i in range(0, len(slots), 5):
        chunk = slots[i:i + 5]
        row = []
        for t in chunk:
            if slot_free(d, t, 60):
                row.append(InlineKeyboardButton(t, callback_data=f"book:time:{t}"))
            else:
                row.append(InlineKeyboardButton(f"⛔ {t}", callback_data=f"book:taken:{t}"))
        rows.append(row)
    rows.append([InlineKeyboardButton("✍️ Своё время", callback_data="book:custom_time")])
    rows.append([InlineKeyboardButton("❌ Отмена", callback_data="book:cancel")])
    return InlineKeyboardMarkup(rows)


def confirm_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Подтвердить запись", callback_data="book:confirm")],
        [InlineKeyboardButton("❌ Отмена", callback_data="book:cancel")],
    ])


# ---------------- вспомогательное ----------------

def svc_text(cat_i: int, svc_i: int) -> str:
    s = CATS[cat_i]["services"][svc_i]
    return (
        f"💅 {s['name']}\n"
        f"⏱ {s['duration']}  ·  💰 {s['price']}"
    )


def photo_path(s: dict):
    p = s.get("photo")
    if p:
        fp = BASE / p
        if fp.exists():
            return fp
    return None


async def send_service_photo(context, cid, s, caption, reply_markup):
    fp = photo_path(s)
    if fp:
        try:
            with open(fp, "rb") as f:
                return await context.bot.send_photo(
                    chat_id=cid, photo=f, caption=caption, reply_markup=reply_markup
                )
        except Exception as e:
            log.warning("photo send failed: %s", e)
    return await context.bot.send_message(chat_id=cid, text=caption, reply_markup=reply_markup)


def category_cover_path(ci: int):
    p = CATS[ci].get("cover")
    if p and (BASE / p).exists():
        return BASE / p
    return None


async def send_category_cover(context, cid, ci, caption, reply_markup):
    fp = category_cover_path(ci)
    if fp:
        try:
            with open(fp, "rb") as f:
                return await context.bot.send_photo(
                    chat_id=cid, photo=f, caption=caption, reply_markup=reply_markup
                )
        except Exception as e:
            log.warning("cover send failed: %s", e)
    return await context.bot.send_message(chat_id=cid, text=caption, reply_markup=reply_markup)


def category_kb(cat_i: int, mode: str):
    kb = services_kb(cat_i, mode)
    rows = [list(r) for r in kb.inline_keyboard]
    rows.insert(-1, [InlineKeyboardButton("📋 Прайс списком", callback_data=f"catlist:{cat_i}")])
    return InlineKeyboardMarkup(rows)


def price_list_text(ci: int) -> str:
    cat = CATS[ci]
    lines = []
    for s in cat["services"]:
        dots = max(2, 42 - len(s["name"]))
        lines.append(f"{s['name']} {'.' * dots} {s['price']} ({s['duration']})")
    return f"<b>{html.escape(cat_label(ci))}</b>\n<pre>{html.escape(chr(10).join(lines))}</pre>"


def summary(st: dict, header: str = "✨ Проверь запись ✨") -> str:
    s = st["svc"]
    return (
        f"{header}\n"
        "──────────────\n"
        f"💅 Услуга: {s['name']}\n"
        f"⏱ Длительность: {s['duration']}\n"
        f"💰 Цена: {s['price']}\n\n"
        f"📅 Дата: {fmt_date(st['date'])}\n"
        f"🕒 Время: {st['time']}\n"
        "──────────────\n"
        f"👤 Имя: {st['name']}\n"
        f"📞 Телефон: {st['phone']}"
    )


async def safe_edit(query, text, reply_markup=None):
    try:
        await query.edit_message_text(text=text, reply_markup=reply_markup)
    except BadRequest:
        try:
            await query.edit_message_caption(caption=text, reply_markup=reply_markup)
        except BadRequest as e:
            log.warning("edit failed: %s", e)


# ---------------- команды ----------------

async def client_start_view(update: Update, context: ContextTypes.DEFAULT_TYPE, admin_kb: bool = False):
    """Главное меню, каким его видит обычный клиент (без админки)."""
    states.pop(update.effective_chat.id, None)
    text = (
        f"✨ Привет! ✨\n"
        f"Я бот студии «{CFG['studio_name']}»\n"
        "──────────────\n"
        "💅 Прайс и услуги\n"
        "📅 Онлайн-запись\n"
        "📍 Адрес и контакты\n\n"
        "Выбирай, что нужно 👇"
    )
    cid = update.effective_chat.id
    kb = ADMIN_KBM if (admin_kb and is_admin(cid)) else main_menu_kb()
    logo = SVC.get("logo")
    if logo and (BASE / logo).exists():
        with open(BASE / logo, "rb") as f:
            await update.message.reply_photo(photo=f, caption=text, reply_markup=kb)
    else:
        await update.message.reply_text(text, reply_markup=kb)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    u = update.effective_user
    cid = update.effective_chat.id
    log.info("START chat=%s user=%s %s @%s", cid, u.first_name, u.last_name, u.username)
    track_user(update)
    new_admin = auto_admin(update)
    await client_start_view(update, context, admin_kb=True)
    if new_admin:
        await update.message.reply_text("👑 Ты назначен администратором — записи будут приходить в этот чат.")


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = update.effective_chat.id
    if is_admin(cid):
        await update.message.reply_text("👑 Админ-панель 👇", reply_markup=ADMIN_KBM)
    elif not admin_ids():
        CFG.setdefault("admin_chat_ids", []).append(cid)
        save_cfg()
        log.info("ADMIN SET: %s", cid)
        await update.message.reply_text(
            "👑 Ты назначен администратором!\n"
            "Теперь все записи клиентов будут прилетать в этот чат."
        )
    else:
        await update.message.reply_text("⛔ Эта команда только для администратора.")


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = update.effective_chat.id
    states.pop(cid, None)
    if is_admin(cid):
        await update.message.reply_text("Отменено. 👑", reply_markup=ADMIN_KBM)
    else:
        await update.message.reply_text("Запись отменена. Начнём заново? 👇", reply_markup=main_menu_kb())


# ---------------- кнопки ----------------

async def on_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await q.answer()
    data = q.data or ""
    cid = update.effective_chat.id

    if data == "menu:main":
        states.pop(cid, None)
        await safe_edit(q, f"✨ Студия «{CFG['studio_name']}» ✨\n\nВыбирай, что нужно 👇", main_menu_kb())
    elif data == "menu:price":
        await safe_edit(q, "💅 Выбери раздел 👇", cats_kb("price"))
    elif data == "menu:book":
        await safe_edit(q, "📅 Запись онлайн\nСначала выбери раздел 👇", cats_kb("book"))
    elif data == "menu:contacts":
        await safe_edit(q, contacts_text(), contacts_kb())
    elif data.startswith("cats:"):
        mode = data.split(":")[1]
        await safe_edit(q, "Выбери раздел 👇", cats_kb(mode))
    elif data.startswith("cat:"):
        _, mode, ci = data.split(":")
        cat = CATS[int(ci)]
        n = len(cat["services"])
        if mode == "price":
            text = f"{cat_label(int(ci))}\nУслуг в разделе: {n}\n\nНажми на услугу — покажу фото и детали 👇"
        else:
            text = f"{cat_label(int(ci))}\nУслуг в разделе: {n}\n\nВыбери услугу для записи 👇"
        await send_category_cover(context, cid, int(ci), text, category_kb(int(ci), mode))
    elif data.startswith("catlist:"):
        ci = int(data.split(":")[1])
        await context.bot.send_message(
            chat_id=cid,
            text=price_list_text(ci),
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("◀ Назад к разделу", callback_data=f"cat:price:{ci}"),
            ]]),
        )
    elif data.startswith("svc:"):
        _, mode, ci, si = data.split(":")
        ci, si = int(ci), int(si)
        s = CATS[ci]["services"][si]
        if mode == "price":
            await send_service_photo(context, cid, s, svc_text(ci, si), detail_kb(ci, si, mode))
        else:
            states[cid] = {"svc": s, "cat_i": ci, "svc_i": si, "step": "date"}
            await send_service_photo(
                context,
                cid,
                s,
                f"{svc_text(ci, si)}\n\n📅 Выбери дату 👇",
                calendar_kb(),
            )
    elif data.startswith("book:date:"):
        st = states.get(cid)
        if not st:
            await safe_edit(q, "Сессия устарела — нажми /start", main_menu_kb())
            return
        d = date.fromisoformat(data.split(":", 2)[2])
        st["date"] = d
        st["step"] = "time"
        await safe_edit(q, f"📅 Дата: {fmt_date(d)}\n🕒 Выбери время 👇", time_kb(d))
    elif data.startswith("book:time:"):
        st = states.get(cid)
        if not st:
            await safe_edit(q, "Сессия устарела — нажми /start", main_menu_kb())
            return
        t = data.split(":", 2)[2]
        if not slot_free(st["date"], t, dur_minutes(st["svc"]["duration"])):
            await q.answer(f"⛔ Время {t} уже занято — выбери другое", show_alert=True)
            await safe_edit(q, f"📅 Дата: {fmt_date(st['date'])}\n🕒 Выбери другое время 👇", time_kb(st["date"]))
            return
        st["time"] = t
        st["step"] = "name"
        await safe_edit(q, "👤 Как тебя зовут? 👇")
    elif data.startswith("book:taken:"):
        t = data.split(":", 2)[2]
        await q.answer(f"⛔ Время {t} уже занято — выбери другое", show_alert=True)
    elif data == "book:custom_time":
        st = states.get(cid)
        if not st:
            await safe_edit(q, "Сессия устарела — нажми /start", main_menu_kb())
            return
        st["step"] = "custom_time"
        await safe_edit(q, "🕒 Напиши удобное время в формате ЧЧ:ММ, например 14:30 👇")
    elif data == "book:cancel":
        states.pop(cid, None)
        await safe_edit(q, "Запись отменена. Начнём заново? 👇", main_menu_kb())
    elif data == "book:confirm":
        st = states.get(cid)
        if not st:
            await safe_edit(q, "Сессия устарела — нажми /start", main_menu_kb())
            return
        if not slot_free(st["date"], st["time"], dur_minutes(st["svc"]["duration"])):
            await q.answer("⏰ Это время только что заняли — выбери другое", show_alert=True)
            st["step"] = "time"
            await safe_edit(q, f"📅 Дата: {fmt_date(st['date'])}\n🕒 Выбери другое время 👇", time_kb(st["date"]))
            return
        states.pop(cid, None)
        await save_booking(update, context, st)
    elif data.startswith("admin:cancel:"):
        bid = data.split(":", 2)[2]
        if not is_admin(update.effective_chat.id):
            await q.answer("⛔ Только администратор может отменять записи", show_alert=True)
            return
        bookings = load_bookings()
        b = next((x for x in bookings if x.get("id") == bid), None)
        if not b:
            await q.answer("Запись не найдена", show_alert=True)
            return
        if b.get("status") == "cancelled":
            await q.answer("Запись уже отменена", show_alert=True)
            return
        b["status"] = "cancelled"
        BOOKINGS_FILE.write_text(json.dumps(bookings, ensure_ascii=False, indent=2), encoding="utf-8")
        log.info("BOOKING %s cancelled by admin", bid)
        await q.answer("Запись отменена")
        try:
            await q.edit_message_text(
                text=q.message.text_html + "\n\n❌ <b>ЗАПИСЬ ОТМЕНЕНА</b>",
                parse_mode="HTML",
            )
        except Exception as e:
            log.warning("edit cancel failed: %s", e)
        try:
            d = date.fromisoformat(b["date"])
            await context.bot.send_message(
                chat_id=b["chat_id"],
                text=(
                    f"❌ Запись на {fmt_date(d)} в {b['time']} ({b['service']}) "
                    "отменена администратором.\nВыбери другое время 👇"
                ),
                reply_markup=main_menu_kb(),
            )
        except Exception as e:
            log.error("client cancel notify failed: %s", e)
    elif data.startswith("admin:confirm:"):
        bid = data.split(":", 2)[2]
        if not is_admin(update.effective_chat.id):
            await q.answer("⛔ Только администратор может подтверждать записи", show_alert=True)
            return
        bookings = load_bookings()
        b = next((x for x in bookings if x.get("id") == bid), None)
        if not b:
            await q.answer("Запись не найдена", show_alert=True)
            return
        if b.get("status") == "cancelled":
            await q.answer("Запись отменена", show_alert=True)
            return
        b["status"] = "confirmed"
        save_bookings(bookings)
        log.info("BOOKING %s confirmed by admin", bid)
        await q.answer("Запись подтверждена ✅")
        try:
            await q.edit_message_text(
                text=q.message.text_html + "\n\n✅ <b>ПОДТВЕРЖДЕНА</b>",
                parse_mode="HTML",
            )
        except Exception as e:
            log.warning("edit confirm failed: %s", e)
        try:
            await context.bot.send_message(
                chat_id=b["chat_id"],
                text=f"✅ Твоя запись подтверждена!\n\n{booking_short(b)}\n\nЖдём тебя 💅",
            )
        except Exception as e:
            log.error("client confirm notify failed: %s", e)
    elif data == "admin:list":
        if not is_admin(update.effective_chat.id):
            await q.answer("⛔ Только для администратора", show_alert=True)
            return
        text, kb = bookings_view()
        await safe_edit(q, text, kb)
    elif data.startswith("admdel:"):
        if not is_admin(update.effective_chat.id):
            await q.answer("⛔ Только для администратора", show_alert=True)
            return
        bid = data.split(":", 1)[1]
        b = booking_by_id(bid)
        if not b:
            await q.answer("Запись не найдена", show_alert=True)
            return
        d = date.fromisoformat(b["date"])
        txt = (
            f"❓ Удалить запись?\n\n"
            f"💅 {b.get('service', '')}\n📅 {fmt_date(d)} в {b.get('time', '')}\n"
            f"👤 {b.get('name', '')} · 📞 {b.get('phone', '')}"
        )
        await safe_edit(q, txt, InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Удалить", callback_data=f"admdelete:{bid}"),
            InlineKeyboardButton("↩ Нет", callback_data="admin:list"),
        ]]))
    elif data.startswith("admdelete:"):
        if not is_admin(update.effective_chat.id):
            await q.answer("⛔ Только для администратора", show_alert=True)
            return
        bid = data.split(":", 1)[1]
        bookings = load_bookings()
        target = next((x for x in bookings if x.get("id") == bid), None)
        if not target:
            await q.answer("Запись не найдена", show_alert=True)
            return
        try:
            await delete_booking_msgs(context, target)
        except Exception:
            pass
        bookings = [x for x in bookings if x.get("id") != bid]
        save_bookings(bookings)
        log.info("BOOKING %s deleted by admin", bid)
        text, kb = bookings_view()
        await safe_edit(q, "🗑 Запись удалена.\n\n" + text, kb)
    elif data == "admclearall":
        if not is_admin(update.effective_chat.id):
            await q.answer("⛔ Только для администратора", show_alert=True)
            return
        n = len(active_sorted())
        await safe_edit(
            q,
            f"🧹 Удалить ВСЕ записи? ({n})",
            InlineKeyboardMarkup([[
                InlineKeyboardButton("✅ Да, удалить", callback_data="admcleary"),
                InlineKeyboardButton("↩ Нет", callback_data="admin:list"),
            ]]),
        )
    elif data == "admcleary":
        if not is_admin(update.effective_chat.id):
            await q.answer("⛔ Только для администратора", show_alert=True)
            return
        save_bookings([])
        log.info("ALL BOOKINGS DELETED by admin")
        text, kb = bookings_view()
        await safe_edit(q, "🧹 Все записи удалены.\n\n" + text, kb)
    elif data == "manual:add":
        if not is_admin(update.effective_chat.id):
            await q.answer("⛔ Только для администратора", show_alert=True)
            return
        states[cid] = {"step": "manual_add"}
        await context.bot.send_message(
            chat_id=cid,
            text=(
                "➕ Добавить запись\n\n"
                "Напиши в формате:\n"
                "ДД.ММ.ГГГГ ЧЧ:ММ | Имя | Услуга\n\n"
                "Пример: 15.12.2026 14:30 | Анна | Маникюр с покрытием ГЕЛЬ\n\n"
                "Отмена — /cancel"
            ),
        )
    elif data.startswith("client:cancel:"):
        bid = data.split(":", 2)[2]
        b = booking_by_id(bid)
        if not b or b.get("status") == "cancelled":
            await q.answer("Запись не найдена или уже отменена", show_alert=True)
            return
        if update.effective_chat.id != b.get("chat_id"):
            await q.answer("⛔ Это не твоя запись", show_alert=True)
            return
        await safe_edit(
            q,
            f"❓ Точно отменить запись?\n\n{booking_short(b)}\n\nВремя снова станет свободным.",
            yesno_kb("client:cancel", bid),
        )
    elif data.startswith("client:cancel_no:"):
        bid = data.split(":", 2)[2]
        b = booking_by_id(bid)
        if b and b.get("status") != "cancelled":
            await safe_edit(q, summary_from_booking(b), client_actions_kb(bid))
        else:
            await q.answer("Запись не найдена", show_alert=True)
    elif data.startswith("client:cancel_yes:"):
        bid = data.split(":", 2)[2]
        bookings = load_bookings()
        b = next((x for x in bookings if x.get("id") == bid), None)
        if not b:
            await q.answer("Запись не найдена", show_alert=True)
            return
        if b.get("status") == "cancelled":
            await q.answer("Запись уже отменена", show_alert=True)
            return
        if update.effective_chat.id != b.get("chat_id"):
            await q.answer("⛔ Это не твоя запись", show_alert=True)
            return
        await delete_booking_msgs(context, b)
        b["status"] = "cancelled"
        save_bookings(bookings)
        log.info("BOOKING %s cancelled by client", bid)
        await safe_edit(q, "❌ Запись отменена.\nВремя снова свободно ✅")
        await notify_admins_request(context, b, "Я хочу отменить запись")
    elif data.startswith("client:move:"):
        bid = data.split(":", 2)[2]
        b = booking_by_id(bid)
        if not b or b.get("status") == "cancelled":
            await q.answer("Запись не найдена или уже отменена", show_alert=True)
            return
        if update.effective_chat.id != b.get("chat_id"):
            await q.answer("⛔ Это не твоя запись", show_alert=True)
            return
        await safe_edit(
            q,
            f"🔄 Перенести запись?\n\n{booking_short(b)}\n\nСтарое время освободится, ты выберешь новое.",
            yesno_kb("client:move", bid),
        )
    elif data.startswith("client:move_no:"):
        bid = data.split(":", 2)[2]
        b = booking_by_id(bid)
        if b and b.get("status") != "cancelled":
            await safe_edit(q, summary_from_booking(b), client_actions_kb(bid))
        else:
            await q.answer("Запись не найдена", show_alert=True)
    elif data.startswith("client:move_yes:"):
        bid = data.split(":", 2)[2]
        bookings = load_bookings()
        b = next((x for x in bookings if x.get("id") == bid), None)
        if not b:
            await q.answer("Запись не найдена", show_alert=True)
            return
        if b.get("status") == "cancelled":
            await q.answer("Запись уже отменена", show_alert=True)
            return
        if update.effective_chat.id != b.get("chat_id"):
            await q.answer("⛔ Это не твоя запись", show_alert=True)
            return
        await delete_booking_msgs(context, b)
        b["status"] = "cancelled"
        b["moved"] = True
        save_bookings(bookings)
        log.info("BOOKING %s moved by client", bid)
        await q.answer("Старое время освобождено ✅")
        await notify_admins_request(context, b, "Я хочу перенести запись")
        found = find_svc_by_name(b["service"])
        if found:
            ci, si = found
            s = CATS[ci]["services"][si]
            states[cid] = {"svc": s, "cat_i": ci, "svc_i": si, "step": "date"}
            await send_service_photo(
                context, cid, s,
                f"{svc_text(ci, si)}\n\n🔄 Выбери новую дату 👇",
                calendar_kb(),
            )
        else:
            s = {"name": b["service"], "duration": b.get("duration", ""), "price": b.get("price", "")}
            states[cid] = {"svc": s, "cat_i": 0, "svc_i": 0, "step": "date"}
            await context.bot.send_message(
                chat_id=cid,
                text=f"🔄 {s['name']}\n\n📅 Выбери новую дату 👇",
                reply_markup=calendar_kb(),
            )


def active_sorted() -> list:
    items = [b for b in load_bookings() if b.get("status") != "cancelled" and not booking_is_past(b)]
    items.sort(key=lambda b: (b.get("date", ""), b.get("time", "")))
    return items


def booking_card(b: dict, num: int) -> str:
    """Карточка записи в стиле «Проверь запись»."""
    d = date.fromisoformat(b["date"])
    lines = [f"✨ Запись {num} ✨", "──────────────"]
    lines.append(f"💅 Услуга: {b.get('service', '')}")
    if b.get("duration"):
        lines.append(f"⏱ Длительность: {b.get('duration')}")
    if b.get("price"):
        lines.append(f"💰 Цена: {b.get('price')}")
    lines.append(f"📅 Дата: {fmt_date(d)}")
    lines.append(f"🕒 Время: {b.get('time', '')}")
    lines.append("──────────────")
    lines.append(f"👤 Имя: {b.get('name', '')}")
    lines.append(f"📞 Телефон: {b.get('phone', '')}")
    lines.append(f"🌐 Источник: {'MAX' if b.get('platform') == 'max' else 'TG'}")
    return "\n".join(lines)


def bookings_list_text() -> str:
    """Список активных записей карточками."""
    items = active_sorted()
    if not items:
        return "📭 Активных записей нет."
    return "\n\n".join(booking_card(b, i) for i, b in enumerate(items, 1))


def bookings_view():
    """Текст + клавиатура: карточки записей и кнопки удаления."""
    items = active_sorted()
    if not items:
        return "📭 Активных записей нет.", InlineKeyboardMarkup([[
            InlineKeyboardButton("↻ Обновить", callback_data="admin:list"),
        ]])
    cards, shown, total = [], [], 0
    for i, b in enumerate(items, 1):
        card = booking_card(b, i)
        if shown and total + len(card) > 3300:
            break
        cards.append(card)
        shown.append(b)
        total += len(card) + 2
    text = "\n\n".join(cards)
    if len(shown) < len(items):
        text += f"\n\n…и ещё {len(items) - len(shown)}"
    buttons = [InlineKeyboardButton(f"🗑 {i}", callback_data=f"admdel:{b['id']}") for i, b in enumerate(shown, 1)]
    rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)]
    rows.append([
        InlineKeyboardButton("↻ Обновить", callback_data="admin:list"),
        InlineKeyboardButton("🗑 Удалить все", callback_data="admclearall"),
    ])
    return text, InlineKeyboardMarkup(rows)


def fmt_schedule_line(b: dict) -> str:
    """Формат мастера: «15 декабря — 14:30 (Анна, Маникюр с покрытием)»."""
    d = date.fromisoformat(b["date"])
    return f"{d.day} {MONTHS_GEN[d.month]} — {b['time']} ({b['name']}, {b['service']})"


def schedule_text() -> str:
    """Актуальные записи (не отменённые и не прошедшие) для мастера."""
    active = [
        b for b in load_bookings()
        if b.get("status") != "cancelled" and not booking_is_past(b)
    ]
    active.sort(key=lambda b: (b.get("date", ""), b.get("time", "")))
    if not active:
        return "Актуальных записей нет"
    return "\n".join(fmt_schedule_line(b) for b in active)


async def cmd_schedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Быстрый просмотр всех актуальных записей мастера."""
    await update.message.reply_text(schedule_text())


def manual_bookings() -> list:
    """Актуальные ручные записи."""
    items = [
        b for b in load_bookings()
        if b.get("manual") and b.get("status") != "cancelled" and not booking_is_past(b)
    ]
    items.sort(key=lambda b: (b.get("date", ""), b.get("time", "")))
    return items


def manual_list_text() -> str:
    items = manual_bookings()
    if not items:
        return "Ручных записей нет"
    return "\n".join(fmt_schedule_line(b) for b in items)


def manual_add_kb():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("➕ Добавить запись", callback_data="manual:add"),
    ]])


async def cmd_manual_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """📝 Ручные записи — список ручных записей + кнопка добавить."""
    await update.message.reply_text(manual_list_text(), reply_markup=manual_add_kb())


def bookings_kb():
    return InlineKeyboardMarkup([[InlineKeyboardButton("↻ Обновить", callback_data="admin:list")]])


ADMIN_LISTS_FILE = BASE / "admin_lists.json"
ADMIN_CHAT_MSGS_FILE = BASE / "admin_chat_msgs.json"


def load_admin_lists() -> dict:
    try:
        return json.loads(ADMIN_LISTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_admin_lists(d: dict):
    ADMIN_LISTS_FILE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


# --- учёт всех сообщений в админ-чате (для полной очистки /67) ---

def _chat_msgs_load() -> dict:
    try:
        return json.loads(ADMIN_CHAT_MSGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _chat_msgs_save(d: dict):
    ADMIN_CHAT_MSGS_FILE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")


def admin_chat_msgs(cid: int) -> list:
    return _chat_msgs_load().get(str(cid), [])


def track_chat_msg(cid: int, mid: int):
    d = _chat_msgs_load()
    lst = d.setdefault(str(cid), [])
    if mid not in lst:
        lst.append(mid)
        if len(lst) > 600:
            del lst[:-600]
    _chat_msgs_save(d)


def clear_chat_msgs(cid: int):
    d = _chat_msgs_load()
    d.pop(str(cid), None)
    _chat_msgs_save(d)


def _track_out(msg):
    try:
        cid = int(msg.chat_id)
        if cid in admin_ids():
            track_chat_msg(cid, msg.message_id)
    except Exception:
        pass


class TrackBot(ExtBot):
    """ExtBot, который запоминает id своих сообщений админам (для /67)."""

    async def send_message(self, *args, **kwargs):
        msg = await super().send_message(*args, **kwargs)
        _track_out(msg)
        return msg

    async def send_photo(self, *args, **kwargs):
        msg = await super().send_photo(*args, **kwargs)
        _track_out(msg)
        return msg

    async def send_document(self, *args, **kwargs):
        msg = await super().send_document(*args, **kwargs)
        _track_out(msg)
        return msg

    async def send_video(self, *args, **kwargs):
        msg = await super().send_video(*args, **kwargs)
        _track_out(msg)
        return msg


async def track_incoming(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = update.effective_chat.id if update.effective_chat else None
    if cid is not None and cid in admin_ids() and update.effective_message:
        track_chat_msg(cid, update.effective_message.message_id)


def track_list_msg(cid: int, mid: int):
    d = load_admin_lists()
    lst = d.setdefault(str(cid), [])
    if mid not in lst:
        lst.append(mid)
    save_admin_lists(d)


async def delete_list_msgs(context, cid: int) -> int:
    d = load_admin_lists()
    lst = d.pop(str(cid), [])
    deleted = 0
    for mid in lst:
        try:
            await context.bot.delete_message(chat_id=cid, message_id=mid)
            deleted += 1
        except Exception:
            pass
    save_admin_lists(d)
    return deleted


def booking_by_id(bid: str):
    return next((b for b in load_bookings() if b.get("id") == bid), None)


def save_bookings(bookings: list):
    store.save_bookings(bookings)


def find_svc_by_name(name: str):
    for ci, cat in enumerate(CATS):
        for si, s in enumerate(cat["services"]):
            if s["name"] == name:
                return ci, si
    return None


def booking_dt(b: dict):
    """Дата+время записи как datetime (или None)."""
    try:
        d = date.fromisoformat(b["date"])
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", (b.get("time") or "").strip())
        if not m:
            return None
        return datetime(d.year, d.month, d.day, int(m.group(1)), int(m.group(2)))
    except Exception:
        return None


def booking_is_past(b: dict, now: datetime = None) -> bool:
    now = now or datetime.now()
    dt = booking_dt(b)
    return dt is not None and dt < now


def booking_short(b: dict) -> str:
    d = date.fromisoformat(b["date"])
    return f"💅 {b['service']}\n📅 {fmt_date(d)} в {b['time']}"


def summary_from_booking(b: dict) -> str:
    d = date.fromisoformat(b["date"])
    return (
        "✅ Заявка отправлена!\n"
        "──────────────\n"
        f"💅 Услуга: {b['service']}\n"
        f"⏱ Длительность: {b.get('duration', '')}\n"
        f"💰 Цена: {b.get('price', '')}\n\n"
        f"📅 Дата: {fmt_date(d)}\n"
        f"🕒 Время: {b['time']}\n"
        "──────────────\n"
        f"👤 Имя: {b['name']}\n"
        f"📞 Телефон: {b['phone']}\n\n"
        "Мы скоро свяжемся с тобой 🥰"
    )


def client_actions_kb(bid: str):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("❌ Отменить", callback_data=f"client:cancel:{bid}"),
        InlineKeyboardButton("🔄 Перенести", callback_data=f"client:move:{bid}"),
    ]])


def yesno_kb(prefix: str, bid: str):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Да", callback_data=f"{prefix}_yes:{bid}"),
        InlineKeyboardButton("↩ Нет", callback_data=f"{prefix}_no:{bid}"),
    ]])


async def delete_booking_msgs(context, b: dict):
    for aid_s, mid in list((b.get("admin_msgs") or {}).items()):
        try:
            await context.bot.delete_message(chat_id=int(aid_s), message_id=mid)
        except Exception:
            pass
    b["admin_msgs"] = {}


async def cleanup_passed(context, cid: int = None) -> int:
    """Удаляет уведомления прошедших записей (в чате cid, если задан). Возвращает число удалённых."""
    deleted = 0
    changed = False
    bookings = load_bookings()
    for b in bookings:
        if b.get("status") == "cancelled" or not booking_is_past(b):
            continue
        for aid_s, mid in list((b.get("admin_msgs") or {}).items()):
            if cid is not None and int(aid_s) != cid:
                continue
            try:
                await context.bot.delete_message(chat_id=int(aid_s), message_id=mid)
                deleted += 1
            except Exception:
                pass
            del b["admin_msgs"][aid_s]
            changed = True
    if changed:
        save_bookings(bookings)
    return deleted


def notify_max_admins(text: str):
    """Дублирует уведомление MAX-админам (записи из TG тоже приходят в MAX)."""
    token = MAX_CFG.get("token")
    ids = MAX_CFG.get("admin_user_ids") or []
    if not token or not ids:
        return
    try:
        import httpx
    except Exception:
        return
    for uid in ids:
        try:
            r = httpx.post(
                "https://platform-api2.max.ru/messages",
                params={"user_id": uid},
                headers={"Authorization": token},
                json={"text": text},
                verify=False,
                timeout=20,
            )
            if r.status_code != 200:
                log.warning("max notify %s: %s %s", uid, r.status_code, r.text[:200])
        except Exception as e:
            log.warning("max notify %s failed: %s", uid, e)


async def notify_admins_request(context, b: dict, want_text: str):
    """Заготовленный текст «я хочу отменить/перенести запись» — всем админам в лс."""
    d = date.fromisoformat(b["date"])
    text = (
        "📩 <b>Запрос от клиента</b>\n\n"
        f"👤 {html.escape(b['name'])} · 📞 {html.escape(b['phone'])}\n"
        f"💬 «{want_text}»\n"
        "──────────────\n"
        f"💅 {html.escape(b['service'])}\n"
        f"📅 {fmt_date(d)} в {html.escape(b['time'])}"
    )
    if b.get("username"):
        text += f"\n\nКлиент: @{html.escape(b['username'])}"
    for aid in admin_ids():
        try:
            await context.bot.send_message(chat_id=aid, text=text, parse_mode="HTML")
        except Exception as e:
            log.error("request notify to %s failed: %s", aid, e)
    plain = (
        "📩 Запрос от клиента\n\n"
        f"👤 {b['name']} · 📞 {b['phone']}\n"
        f"💬 «{want_text}»\n"
        "──────────────\n"
        f"💅 {b['service']}\n"
        f"📅 {fmt_date(d)} в {b['time']}"
    )
    notify_max_admins(plain)


def auto_admin(update: Update) -> bool:
    """Автоматически назначает @alisabennson администратором."""
    u = update.effective_user
    if u and u.username and u.username.lower() == "alisabennson" and not is_admin(u.id):
        CFG.setdefault("admin_chat_ids", []).append(u.id)
        save_cfg()
        log.info("AUTO-ADMIN %s (%s)", u.id, u.username)
        return True
    return False


async def cmd_bookings(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Только для администратора.")
        return
    text, kb = bookings_view()
    msg = await update.message.reply_text(text, reply_markup=kb)
    track_list_msg(update.effective_chat.id, msg.message_id)


async def cmd_log(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Кто заходил в бота — список с юзернеймами."""
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Только для администратора.")
        return
    users = load_users()
    if not users:
        await update.message.reply_text("📇 Пока никто не заходил в бота.")
        return
    rows = sorted(users.values(), key=lambda x: x.get("last_seen", ""), reverse=True)
    lines = [f"📇 Кто заходил в бота ({len(rows)})\n──────────────"]
    for i, u in enumerate(rows, 1):
        name = " ".join([x for x in [u.get("first_name"), u.get("last_name")] if x]) or "—"
        un = f" (@{u['username']})" if u.get("username") else ""
        seen = u.get("last_seen", "")[:16].replace("T", " ")
        lines.append(
            f"{i}. {name}{un}\n"
            f"   🕒 заходил: {seen} · ✉️ сообщений: {u.get('msgs', 0)}"
        )
    await update.message.reply_text("\n".join(lines))


async def cmd_67(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Полностью чистит чат (все сообщения бота и админа), оставляет только меню с записями."""
    cid = update.effective_chat.id
    if not is_admin(cid):
        await update.message.reply_text("⛔ Только для администратора.")
        return
    ids = set(admin_chat_msgs(cid)) | set(load_admin_lists().get(str(cid), []))
    bookings = load_bookings()
    for b in bookings:
        m = (b.get("admin_msgs") or {}).get(str(cid))
        if m:
            ids.add(m)
    ids.add(update.effective_message.message_id)
    deleted = 0
    for mid in sorted(ids):
        try:
            await context.bot.delete_message(chat_id=cid, message_id=mid)
            deleted += 1
        except Exception:
            pass
    clear_chat_msgs(cid)
    d = load_admin_lists()
    d.pop(str(cid), None)
    save_admin_lists(d)
    for b in bookings:
        msgs = b.get("admin_msgs") or {}
        msgs.pop(str(cid), None)
        b["admin_msgs"] = msgs
    active = [b for b in bookings if b.get("status") != "cancelled" and not booking_is_past(b)]
    erased = len(bookings) - len(active)
    save_bookings(active)
    text, kb = bookings_view()
    if erased:
        text += f"\n\n🧹 Из истории удалено записей: {erased}"
    msg = await update.message.reply_text(text, reply_markup=kb)
    track_list_msg(cid, msg.message_id)


def parse_price(s: str) -> int:
    m = re.search(r"(\d[\d\s]*)", s or "")
    if not m:
        return 0
    return int(re.sub(r"\s", "", m.group(1)))


def stats_text() -> str:
    bookings = load_bookings()
    today = date.today()

    def in_last(b, days):
        try:
            dd = date.fromisoformat(b.get("date", ""))
        except Exception:
            return False
        return today - timedelta(days=days - 1) <= dd <= today and b.get("status") != "cancelled"

    def rev(days):
        return sum(parse_price(b.get("price", "")) for b in bookings if in_last(b, days))

    upcoming = [b for b in bookings if b.get("status") != "cancelled" and not booking_is_past(b)]
    cancelled = [b for b in bookings if b.get("status") == "cancelled"]
    n7 = sum(1 for b in bookings if in_last(b, 7))
    n30 = sum(1 for b in bookings if in_last(b, 30))
    r7 = f"{rev(7):,}".replace(",", " ")
    r30 = f"{rev(30):,}".replace(",", " ")
    return (
        "📊 Статистика\n"
        "──────────────\n"
        f"За 7 дней: {n7} записей · ~{r7} ₽\n"
        f"За 30 дней: {n30} записей · ~{r30} ₽\n"
        "──────────────\n"
        f"🔜 Предстоящих: {len(upcoming)}\n"
        f"🗂 Всего в журнале: {len(bookings)} (отменено: {len(cancelled)})"
    )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Только для администратора.")
        return
    await update.message.reply_text(stats_text())


async def cmd_excel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Только для администратора.")
        return
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Записи"
    ws.append(["Дата", "Время", "Услуга", "Длительность", "Цена", "Имя", "Телефон", "Статус", "Создано"])
    for b in load_bookings():
        ws.append([
            b.get("date"), b.get("time"), b.get("service"), b.get("duration"),
            b.get("price"), b.get("name"), b.get("phone"), b.get("status"), b.get("created"),
        ])
    path = BASE / "записи.xlsx"
    wb.save(path)
    with open(path, "rb") as f:
        await update.message.reply_document(document=f, filename="записи.xlsx")
    log.info("EXCEL export: %s", path)


async def do_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE, raw: str):
    if not is_admin(update.effective_chat.id):
        await update.message.reply_text("⛔ Только для администратора.")
        return
    parts = raw.strip().split(None, 1)
    msg = parts[1].strip() if len(parts) > 1 else ""
    if not msg:
        await update.message.reply_text(
            "📢 Напиши: /рассылка и текст через пробел\n"
            "Пример: /рассылка В среду -20% на педикюр! 💅"
        )
        return
    chats = {b["chat_id"] for b in load_bookings() if b.get("chat_id")}
    ok = 0
    for c in chats:
        try:
            await context.bot.send_message(
                chat_id=c,
                text=f"📢 Студия «{CFG['studio_name']}»:\n\n{msg}",
            )
            ok += 1
        except Exception as e:
            log.warning("broadcast to %s failed: %s", c, e)
    await update.message.reply_text(f"📢 Рассылка отправлена: {ok} из {len(chats)} клиентов.")


async def cmd_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await do_broadcast(update, context, update.message.text or "")


REMIND_1D = (
    "📅 Напоминаем: завтра у тебя запись!\n\n"
    "{short}\n\n"
    "Если не сможешь прийти — отмени или перенеси прямо в боте 👇"
)
REMIND_1H = (
    "⏰ Напоминаем: у тебя запись через час!\n\n"
    "{short}\n\n"
    "Ждём тебя 💅"
)


async def reminder_job(context: ContextTypes.DEFAULT_TYPE):
    now = datetime.now()
    bookings = load_bookings()
    changed = False
    for b in bookings:
        if b.get("status") not in ("new", "confirmed"):
            continue
        dt = booking_dt(b)
        if not dt:
            continue
        delta = dt - now
        reminded = set(b.get("reminded") or [])
        if timedelta(hours=23) <= delta <= timedelta(hours=25) and "1d" not in reminded:
            try:
                await context.bot.send_message(
                    chat_id=b["chat_id"],
                    text=REMIND_1D.format(short=booking_short(b)),
                )
                reminded.add("1d")
                changed = True
                log.info("REMIND 1d to %s (%s)", b["chat_id"], b["id"])
            except Exception as e:
                log.warning("remind 1d to %s failed: %s", b["chat_id"], e)
        if timedelta(minutes=45) <= delta <= timedelta(minutes=75) and "1h" not in reminded:
            try:
                await context.bot.send_message(
                    chat_id=b["chat_id"],
                    text=REMIND_1H.format(short=booking_short(b)),
                )
                reminded.add("1h")
                changed = True
                log.info("REMIND 1h to %s (%s)", b["chat_id"], b["id"])
            except Exception as e:
                log.warning("remind 1h to %s failed: %s", b["chat_id"], e)
        b["reminded"] = sorted(reminded)
    if changed:
        save_bookings(bookings)


def contacts_text() -> str:
    text = (
        f"📍 Студия «{CFG['studio_name']}»\n"
        f"🗺 {CFG['address']}\n"
        "──────────────\n"
        f"⏰ Ежедневно {int(CFG.get('work_start', 10))}:00 – {int(CFG.get('work_end', 20))}:00\n"
    )
    offs = [int(x) for x in (CFG.get("days_off") or [])]
    if offs:
        text += f"🚫 Выходной: {', '.join(WD[x] for x in sorted(offs))}\n"
    text += (
        "──────────────\n"
        "💬 Остались вопросы — напиши сюда, администратор ответит 🙂"
    )
    return text


def contacts_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "🗺 Открыть на карте",
            url="https://yandex.ru/maps/?text=" + quote(CFG["address"]),
        )],
        [InlineKeyboardButton("💻 Запись на сайте", url=CFG["site_booking_url"])],
        [InlineKeyboardButton("💬 Мы в MAX", url=MAX_BOT_URL)],
        [InlineKeyboardButton("◀ В меню", callback_data="menu:main")],
    ])


async def save_booking(update: Update, context: ContextTypes.DEFAULT_TYPE, st: dict):
    q = update.callback_query
    u = update.effective_user
    cid = update.effective_chat.id
    rec = {
        "id": datetime.now().strftime("%Y%m%d%H%M%S%f"),
        "created": datetime.now().isoformat(timespec="seconds"),
        "chat_id": cid,
        "username": u.username,
        "first_name": u.first_name,
        "last_name": u.last_name,
        "service": st["svc"]["name"],
        "duration": st["svc"]["duration"],
        "price": st["svc"]["price"],
        "date": st["date"].isoformat(),
        "time": st["time"],
        "name": st["name"],
        "phone": st["phone"],
        "status": "new",
        "admin_msgs": {},
    }

    # экран клиента: успех + кнопки «Отменить»/«Перенести»
    text = summary(st, "✅ Заявка отправлена!") + "\nМы скоро свяжемся с тобой 🥰"
    await safe_edit(q, text, client_actions_kb(rec["id"]))

    # уведомления админам (дублируются каждому в лс)
    admins = admin_ids()
    if admins:
        admin_text = (
            "📝 <b>НОВАЯ ЗАПИСЬ</b>\n\n"
            f"💅 Услуга: {html.escape(st['svc']['name'])}\n"
            f"⏱ Длительность: {html.escape(st['svc']['duration'])}\n"
            f"💰 Цена: {html.escape(st['svc']['price'])}\n\n"
            f"📅 Дата: {fmt_date_long(st['date'])}\n"
            f"🕒 Время: {html.escape(st['time'])}\n\n"
            f"👤 Имя: {html.escape(st['name'])}\n"
            f"📞 Телефон: {html.escape(st['phone'])}\n"
        )
        if u.username:
            admin_text += f"\nОт клиента: @{html.escape(u.username)} ({html.escape(u.first_name or '')} {html.escape(u.last_name or '')})"
        kb = InlineKeyboardMarkup([[
            InlineKeyboardButton("✅ Подтвердить", callback_data=f"admin:confirm:{rec['id']}"),
            InlineKeyboardButton("❌ Отменить запись", callback_data=f"admin:cancel:{rec['id']}"),
        ]])
        for aid in admins:
            try:
                msg = await context.bot.send_message(
                    chat_id=aid,
                    text=admin_text,
                    parse_mode="HTML",
                    reply_markup=kb,
                )
                rec["admin_msgs"][str(aid)] = msg.message_id
            except Exception as e:
                log.error("admin notify to %s failed: %s", aid, e)
        await cleanup_passed(context)
    else:
        log.warning("Админы не заданы — запись только в bookings.json (команда /admin это исправит)")

    notify_max_admins(
        "📝 НОВАЯ ЗАПИСЬ (TG)\n\n"
        f"💅 Услуга: {st['svc']['name']}\n"
        f"⏱ Длительность: {st['svc']['duration']}\n"
        f"💰 Цена: {st['svc']['price']}\n\n"
        f"📅 Дата: {fmt_date_long(st['date'])}\n"
        f"🕒 Время: {st['time']}\n\n"
        f"👤 Имя: {st['name']}\n"
        f"📞 Телефон: {st['phone']}"
    )

    bookings = load_bookings()
    bookings.append(rec)
    save_bookings(bookings)
    log.info("BOOKING %s: %s | %s | %s", rec["id"], rec["service"], rec["date"], rec["time"])


# ---------------- текст ----------------

async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    cid = update.effective_chat.id
    st = states.get(cid)
    text = update.message.text.strip()
    track_user(update)

    # псевдокоманды кириллицей (Telegram не даёт их зарегистрировать)
    if text.lower().lstrip("/") == "записи":
        await cmd_bookings(update, context)
        return
    if text.lower().lstrip("/") == "67":
        await cmd_67(update, context)
        return
    if text.lower().lstrip("/") == "лог":
        await cmd_log(update, context)
        return
    if text.lower().startswith("/рассылка"):
        await do_broadcast(update, context, text)
        return

    # кнопки админ-панели
    if text == "📋 Записи":
        await cmd_bookings(update, context)
        return
    if text == "🗑 Удалить запись" and is_admin(cid):
        text_view, kb = bookings_view()
        await update.message.reply_text(text_view, reply_markup=kb)
        return
    if text == "📊 Статистика":
        await cmd_stats(update, context)
        return
    if text == "📤 Excel":
        await cmd_excel(update, context)
        return
    if text == "📢 Рассылка":
        await do_broadcast(update, context, "/рассылка")
        return
    if text == "📇 Кто заходил":
        await cmd_log(update, context)
        return
    if text == "🧹 Чистка /67":
        await cmd_67(update, context)
        return
    if text == "👁 Взгляд клиента":
        await client_start_view(update, context)
        return
    if text in ("📅 Мои записи", "📝 Ручные записи") and is_admin(cid):
        await cmd_manual_list(update, context)
        return
    if text == "📦 Прочее" and is_admin(cid):
        await update.message.reply_text("📦 Прочее 👇", reply_markup=ADMIN_MORE_KBM)
        return
    if text == "◀ Назад" and is_admin(cid):
        await update.message.reply_text("👑 Админ-панель 👇", reply_markup=ADMIN_KBM)
        return
    if text == "➕ Добавить запись" and is_admin(cid):
        states[cid] = {"step": "manual_add"}
        await update.message.reply_text(
            "➕ Добавить запись\n\n"
            "Напиши в формате:\n"
            "ДД.ММ.ГГГГ ЧЧ:ММ | Имя | Услуга\n\n"
            "Пример: 15.12.2026 14:30 | Анна | Маникюр с покрытием ГЕЛЬ\n\n"
            "Отмена — /cancel"
        )
        return

    if st and st.get("step") == "manual_add":
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 3:
            await update.message.reply_text(
                "⚠️ Формат: ДД.ММ.ГГГГ ЧЧ:ММ | Имя | Услуга\n"
                "Пример: 15.12.2026 14:30 | Анна | Маникюр с покрытием ГЕЛЬ"
            )
            return
        m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2})", parts[0])
        if not m:
            await update.message.reply_text("⚠️ Не понял дату/время. Формат: ДД.ММ.ГГГГ ЧЧ:ММ | Имя | Услуга")
            return
        dd, mm, yy, hh, mi = map(int, m.groups())
        try:
            d = date(yy, mm, dd)
        except ValueError:
            await update.message.reply_text("⚠️ Такой даты нет — проверь и напиши ещё раз.")
            return
        if not (0 <= hh <= 23 and 0 <= mi <= 59):
            await update.message.reply_text("⚠️ Проверь время (ЧЧ:ММ).")
            return
        u = update.effective_user
        rec = {
            "id": datetime.now().strftime("%Y%m%d%H%M%S%f"),
            "created": datetime.now().isoformat(timespec="seconds"),
            "chat_id": cid,
            "username": u.username,
            "first_name": u.first_name,
            "last_name": u.last_name,
            "service": parts[2] or "Услуга",
            "duration": "",
            "price": "",
            "date": d.isoformat(),
            "time": f"{hh:02d}:{mi:02d}",
            "name": parts[1] or "Клиент",
            "phone": "",
            "status": "new",
            "admin_msgs": {},
            "manual": True,
        }
        bookings = load_bookings()
        bookings.append(rec)
        save_bookings(bookings)
        states.pop(cid, None)
        log.info("MANUAL BOOKING %s: %s | %s | %s", rec["id"], rec["service"], rec["date"], rec["time"])
        await update.message.reply_text("✅ Запись добавлена:\n" + fmt_schedule_line(rec), reply_markup=ADMIN_KBM)
        return

    if st and st.get("step") == "custom_time":
        if not re.fullmatch(r"\d{1,2}:\d{2}", text):
            await update.message.reply_text("⏰ Напиши время в формате ЧЧ:ММ, например 14:30 👇")
            return
        if not slot_free(st["date"], text, dur_minutes(st["svc"]["duration"])):
            await update.message.reply_text("⛔ Это время уже занято. Напиши другое время в формате ЧЧ:ММ 👇")
            return
        st["time"] = text
        st["step"] = "name"
        await update.message.reply_text("👤 Как тебя зовут? 👇")
    elif st and st.get("step") == "name":
        if len(text) > 60:
            await update.message.reply_text("Слишком длинно, напиши имя покороче 👇")
            return
        st["name"] = text
        st["step"] = "phone"
        await update.message.reply_text("📞 Номер телефона — чтобы мы могли связаться 👇")
    elif st and st.get("step") == "phone":
        digits = re.sub(r"\D", "", text)
        if not (10 <= len(digits) <= 12):
            await update.message.reply_text("🤔 Не похоже на номер. Напиши, например: +7 900 123-45-67 👇")
            return
        st["phone"] = text
        st["step"] = "confirm"
        await send_service_photo(context, cid, st["svc"], summary(st), confirm_kb())
    else:
        log.info("TEXT from %s: %s", cid, text)
        auto_admin(update)
        await update.message.reply_text(
            f"✨ Студия «{CFG['studio_name']}» ✨\n\nВыбирай, что нужно 👇",
            reply_markup=main_menu_kb(),
        )


def main():
    app = Application.builder().bot(TrackBot(CFG["token"])).build()
    app.add_handler(MessageHandler(filters.ALL, track_incoming), group=-1)
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("bookings", cmd_bookings))
    app.add_handler(CommandHandler("67", cmd_67))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("excel", cmd_excel))
    app.add_handler(CommandHandler("broadcast", cmd_broadcast))
    app.add_handler(CommandHandler("log", cmd_log))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CallbackQueryHandler(on_cb))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.job_queue.run_repeating(reminder_job, interval=60, first=10)
    log.info("Бот «%s» запущен, admins=%s", CFG["studio_name"], admin_ids())
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
