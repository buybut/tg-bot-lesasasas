# -*- coding: utf-8 -*-
"""MAX-бот студии «alisabennson» (Советская 43, Серпухов).
Общая база с Telegram-ботом: store.py (data.sqlite).
Записи из MAX видны в TG (занятые слоты/списки), уведомления уходят
в MAX-админам и дублируются в Telegram-админам.
"""
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / "vendor2"))

import httpx

import store

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(BASE / "max_bot.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger("max")

CFG = json.loads((BASE / "config.json").read_text(encoding="utf-8"))
SVC = json.loads((BASE / "services.json").read_text(encoding="utf-8"))
CATS = SVC["categories"]
MAX_CFG = json.loads((BASE / "max_config.json").read_text(encoding="utf-8"))
if os.getenv("TG_BOT_TOKEN"):
    CFG["token"] = os.getenv("TG_BOT_TOKEN")
elif os.getenv("BOT_TOKEN"):
    CFG["token"] = os.getenv("BOT_TOKEN")
elif os.getenv("TELEGRAM_BOT_TOKEN"):
    CFG["token"] = os.getenv("TELEGRAM_BOT_TOKEN")
TOKEN = os.getenv("MAX_BOT_TOKEN") or os.getenv("MAX_TOKEN") or MAX_CFG["token"]
MARKER_FILE = BASE / "max_marker.json"

WD = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
CAT_ICONS = ["🎁", "🎨", "🧖‍♀️", "💅", "👁", "⚡", "🎓"]

states = {}  # user_id -> dict


def cat_label(i):
    icon = CAT_ICONS[i] if i < len(CAT_ICONS) else "💠"
    return f"{icon} {CATS[i]['name']}"


def is_admin(uid):
    try:
        return int(uid) in [int(x) for x in (MAX_CFG.get("admin_user_ids") or [])]
    except Exception:
        return False


CURRENT_UID = None


# ---------------- MAX API ----------------

class MaxApi:
    def __init__(self, token):
        self.http = httpx.Client(
            base_url="https://platform-api2.max.ru",
            headers={"Authorization": token},
            verify=False,
            timeout=60,
        )

    def me(self):
        return self.http.get("/me").json()

    def updates(self, marker):
        params = {
            "timeout": 30,
            "limit": 100,
            "types": "message_created,message_callback,bot_started",
        }
        if marker is not None:
            params["marker"] = marker
        return self.http.get("/updates", params=params).json()

    def send(self, user_id, text, buttons=None, image_url=None):
        body = {"text": text}
        atts = []
        if image_url:
            atts.append({"type": "image", "payload": {"url": image_url}})
        if buttons is not None:
            atts.append({"type": "inline_keyboard", "payload": {"buttons": buttons}})
        if atts:
            body["attachments"] = atts
        r = self.http.post("/messages", params={"user_id": user_id}, json=body)
        if r.status_code != 200:
            log.error("send to %s failed: %s %s", user_id, r.status_code, r.text[:300])
            return None
        data = r.json()
        return data.get("message", data)

    def answer(self, callback_id, text=None, buttons=None, notification=None):
        body = {}
        if text is not None:
            body["message"] = {"text": text}
            body["message"]["attachments"] = (
                [{"type": "inline_keyboard", "payload": {"buttons": buttons}}]
                if buttons is not None else []
            )
        if notification:
            body["notification"] = notification
        try:
            r = self.http.post("/answers", params={"callback_id": callback_id}, json=body)
            if r.status_code != 200:
                log.error("answer failed: %s %s", r.status_code, r.text[:300])
        except Exception as e:
            log.error("answer exception: %s", e)

    def send_file(self, user_id, path, text=""):
        """Загружает файл в MAX и отправляет пользователю."""
        path = Path(path)
        try:
            r = self.http.post("/uploads", params={"type": "file"})
            data = r.json()
            url = data.get("url")
            token = data.get("token")
            if not url:
                log.error("uploads file: %s", r.text[:200])
                return
            with open(path, "rb") as f:
                ru = self.http.post(url, files={"data": (path.name, f)}, headers={"Authorization": TOKEN})
            if ru.status_code not in (200, 201):
                log.warning("file upload: %s %s", ru.status_code, ru.text[:200])
            if not token:
                try:
                    jd = ru.json()
                    token = jd.get("token") or (jd.get("photos") or {}).get("photoIds", {}).get("token")
                except Exception:
                    pass
            if not token:
                log.error("no token for file upload: %s", ru.text[:200])
                return
            for attempt in range(6):
                rr = self.http.post(
                    "/messages", params={"user_id": user_id},
                    json={"text": text, "attachments": [{"type": "file", "payload": {"token": token}}]},
                )
                if rr.status_code == 200:
                    return rr.json()
                log.warning("send file attempt %s: %s %s", attempt, rr.status_code, rr.text[:200])
                time.sleep(3)
        except Exception as e:
            log.error("send_file error: %s", e)


def btn(text, payload):
    return {"type": "callback", "text": text, "payload": payload}


def link_btn(text, url):
    return {"type": "link", "text": text, "url": url}


# ---------------- данные ----------------

def load_bookings():
    return store.load_bookings()


def save_bookings(bookings):
    store.save_bookings(bookings)


def dur_minutes(s):
    total = 0
    mh = re.search(r"(\d+)\s*ч", s or "")
    mm = re.search(r"(\d+)\s*мин", s or "")
    if mh:
        total += int(mh.group(1)) * 60
    if mm:
        total += int(mm.group(1))
    return total or 60


def parse_hhmm(t):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", (t or "").strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def occupied_ranges(d):
    out = []
    for b in load_bookings():
        if b.get("status") == "cancelled" or b.get("date") != d.isoformat():
            continue
        s = parse_hhmm(b.get("time"))
        if s is None:
            continue
        out.append((s, s + dur_minutes(b.get("duration", ""))))
    return out


def slot_free(d, slot, dur_min):
    s = parse_hhmm(slot)
    if s is None:
        return False
    e = s + dur_min
    return not any(s < re_ and r_s < e for r_s, re_ in occupied_ranges(d))


def fmt_date(d):
    return f"{d.day:02d}.{d.month:02d} ({WD[d.weekday()]})"


def fmt_date_long(d):
    return f"{d.day} {['января', 'февраля', 'марта', 'апреля', 'мая', 'июня', 'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря'][d.month - 1]} ({WD[d.weekday()].lower()})"


def track_user(user):
    try:
        data = store.load_users()
        key = f"max:{user.get('user_id')}"
        now = datetime.now().isoformat(timespec="seconds")
        rec = data.get(key, {"chat_id": user.get("user_id"), "platform": "max"})
        rec.update({
            "username": user.get("username"),
            "first_name": user.get("first_name"),
            "last_name": user.get("last_name"),
            "last_seen": now,
        })
        rec.setdefault("first_seen", now)
        rec["msgs"] = rec.get("msgs", 0) + 1
        data[key] = rec
        store.save_users(data)
    except Exception:
        pass


# ---------------- клавиатуры ----------------

def menu_rows():
    rows = client_menu_rows()
    if CURRENT_UID and is_admin(CURRENT_UID):
        rows.insert(2, [btn("👑 Админ-панель", "adm:panel")])
    return rows


def cats_rows(mode):
    rows = [[btn(f"{cat_label(i)} »", f"cat{mode}:{i}")] for i in range(len(CATS))]
    rows.append([btn("◀ Назад", "main")])
    return rows


def services_rows(cat_i, mode):
    rows = []
    for j, s in enumerate(CATS[cat_i]["services"]):
        rows.append([btn(f"{s['name']} · {s['price']}", f"svc{mode}:{cat_i}:{j}")])
    rows.append([btn("◀ Назад", f"back:{mode}")])
    return rows


def calendar_rows():
    off = {int(x) for x in (CFG.get("days_off") or [])}
    days = []
    d = date.today() + timedelta(days=1)
    while len(days) < int(CFG.get("calendar_days", 14)):
        if d.weekday() not in off:
            days.append(d)
        d += timedelta(days=1)
    rows = []
    for i in range(0, len(days), 4):
        rows.append([
            btn(f"{x.day:02d}.{x.month:02d} {WD[x.weekday()]}", f"d:{x.isoformat()}")
            for x in days[i:i + 4]
        ])
    rows.append([btn("❌ Отмена", "bcancel")])
    return rows


def time_rows(d):
    start_h = int(CFG.get("work_start", 10))
    end_h = int(CFG.get("work_end", 20))
    slots = [f"{h:02d}:00" for h in range(start_h, end_h)]
    rows = []
    for i in range(0, len(slots), 5):
        row = []
        for t in slots[i:i + 5]:
            if slot_free(d, t, 60):
                row.append(btn(t, f"t:{t}"))
            else:
                row.append(btn(f"⛔ {t}", "taken"))
        rows.append(row)
    rows.append([btn("✍️ Своё время", "custom")])
    rows.append([btn("❌ Отмена", "bcancel")])
    return rows


def svc_text(ci, si):
    s = CATS[ci]["services"][si]
    return f"💅 {s['name']}\n⏱ {s['duration']}  ·  💰 {s['price']}"


def summary(st):
    s = st["svc"]
    return (
        "✨ Проверь запись ✨\n"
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


def contacts_text():
    text = (
        f"📍 Студия «{CFG['studio_name']}»\n"
        f"🗺 {CFG['address']}\n"
        "──────────────\n"
        f"⏰ Ежедневно {int(CFG.get('work_start', 10))}:00 – {int(CFG.get('work_end', 20))}:00\n"
        "──────────────\n"
        "💬 Остались вопросы — напиши сюда, администратор ответит 🙂"
    )
    return text


def contacts_rows():
    from urllib.parse import quote
    return [
        [link_btn("🗺 Открыть на карте", "https://yandex.ru/maps/?text=" + quote(CFG["address"]))],
        [link_btn("💻 Запись на сайте", CFG["site_booking_url"])],
        [link_btn("✈️ Мы в Telegram", CFG.get("tg_bot_url") or "https://t.me/alisabennson_bot")],
        [btn("◀ В меню", "main")],
    ]


# ---------------- уведомления ----------------

def tg_send(chat_id, text, parse_mode=None):
    try:
        body = {"chat_id": chat_id, "text": text}
        if parse_mode:
            body["parse_mode"] = parse_mode
        r = httpx.post(
            f"https://api.telegram.org/bot{CFG['token']}/sendMessage",
            json=body, timeout=20,
        )
        if r.status_code != 200:
            log.error("TG notify %s failed: %s %s", chat_id, r.status_code, r.text[:200])
    except Exception as e:
        log.error("TG notify %s exception: %s", chat_id, e)


def notify_admins_new(b):
    s_name = b.get("service", "")
    d = date.fromisoformat(b["date"])
    plain = (
        "📝 НОВАЯ ЗАПИСЬ (MAX)\n\n"
        f"💅 Услуга: {s_name}\n"
        f"⏱ Длительность: {b.get('duration', '')}\n"
        f"💰 Цена: {b.get('price', '')}\n\n"
        f"📅 Дата: {fmt_date_long(d)}\n"
        f"🕒 Время: {b.get('time', '')}\n\n"
        f"👤 Имя: {b.get('name', '')}\n"
        f"📞 Телефон: {b.get('phone', '')}\n"
    )
    btns = [[btn("✅ Подтвердить", f"ac:{b.get('id')}"), btn("❌ Отменить", f"ax:{b.get('id')}")]]
    for uid in MAX_CFG.get("admin_user_ids", []):
        api.send(uid, plain, btns)
    tg_plain = (
        "📝 <b>НОВАЯ ЗАПИСЬ (MAX)</b>\n\n"
        f"💅 Услуга: {s_name}\n"
        f"⏱ Длительность: {b.get('duration', '')}\n"
        f"💰 Цена: {b.get('price', '')}\n\n"
        f"📅 Дата: {fmt_date_long(d)}\n"
        f"🕒 Время: {b.get('time', '')}\n\n"
        f"👤 Имя: {b.get('name', '')}\n"
        f"📞 Телефон: {b.get('phone', '')}"
    )
    for chat_id in CFG.get("admin_chat_ids", []):
        tg_send(chat_id, tg_plain, parse_mode="HTML")


def notify_admins_request(b, want_text):
    d = date.fromisoformat(b["date"])
    plain = (
        "📩 Запрос от клиента\n\n"
        f"👤 {b.get('name', '')} · 📞 {b.get('phone', '')}\n"
        f"💬 «{want_text}»\n"
        "──────────────\n"
        f"💅 {b.get('service', '')}\n"
        f"📅 {fmt_date(d)} в {b.get('time', '')}"
    )
    for uid in MAX_CFG.get("admin_user_ids", []):
        api.send(uid, plain)
    tg_plain = (
        "📩 <b>Запрос от клиента (MAX)</b>\n\n"
        f"👤 {b.get('name', '')} · 📞 {b.get('phone', '')}\n"
        f"💬 «{want_text}»\n"
        "──────────────\n"
        f"💅 {b.get('service', '')}\n"
        f"📅 {fmt_date(d)} в {b.get('time', '')}"
    )
    for chat_id in CFG.get("admin_chat_ids", []):
        tg_send(chat_id, tg_plain, parse_mode="HTML")


# ---------------- админка MAX ----------------

MONTHS_GEN = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля", 5: "мая", 6: "июня",
    7: "июля", 8: "августа", 9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}


def client_menu_rows():
    return [
        [btn("💅 Прайс и услуги", "price"), btn("📅 Записаться", "book")],
        [btn("🎁 Акции", "catp:0"), btn("📍 Адрес и контакты", "contacts")],
        [link_btn("✈️ Мы в Telegram", CFG.get("tg_bot_url") or "https://t.me/alisabennson_bot")],
    ]


def booking_is_past(b):
    try:
        d = date.fromisoformat(b["date"])
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", (b.get("time") or "").strip())
        if not m:
            return False
        return datetime(d.year, d.month, d.day, int(m.group(1)), int(m.group(2))) < datetime.now()
    except Exception:
        return False


def active_bookings():
    return [b for b in load_bookings() if b.get("status") != "cancelled" and not booking_is_past(b)]


def fmt_schedule_line(b):
    d = date.fromisoformat(b["date"])
    return f"{d.day} {MONTHS_GEN[d.month]} — {b.get('time', '')} ({b.get('name', '')}, {b.get('service', '')})"


def booking_card(b, num):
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


def bookings_list_text():
    active = active_bookings()
    active.sort(key=lambda b: (b.get("date", ""), b.get("time", "")))
    if not active:
        return "📭 Активных записей нет."
    return "\n\n".join(booking_card(b, i) for i, b in enumerate(active, 1))


def manual_list_text():
    items = [b for b in active_bookings() if b.get("manual")]
    items.sort(key=lambda b: (b.get("date", ""), b.get("time", "")))
    if not items:
        return "Ручных записей нет"
    return "\n".join(fmt_schedule_line(b) for b in items)


def parse_price(s):
    m = re.search(r"(\d[\d\s]*)", s or "")
    if not m:
        return 0
    return int(re.sub(r"\s", "", m.group(1)))


def stats_text():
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

    upcoming = active_bookings()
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


def log_text():
    users = store.load_users()
    if not users:
        return "📇 Пока никто не заходил в бота."
    rows = sorted(users.values(), key=lambda x: x.get("last_seen", ""), reverse=True)
    lines = [f"📇 Кто заходил в бота ({len(rows)})\n──────────────"]
    for i, u in enumerate(rows, 1):
        name = " ".join([x for x in [u.get("first_name"), u.get("last_name")] if x]) or "—"
        un = f" (@{u['username']})" if u.get("username") else ""
        plat = "MAX" if u.get("platform") == "max" else "TG"
        seen = (u.get("last_seen") or "")[:16].replace("T", " ")
        lines.append(f"{i}. {name}{un} [{plat}]\n   🕒 заходил: {seen} · ✉️ сообщений: {u.get('msgs', 0)}")
    return "\n".join(lines)


def admin_menu_rows():
    return [
        [btn("📋 Записи", "adm:list"), btn("📝 Ручные записи", "adm:manual")],
        [btn("🗑 Удалить запись", "adm:dellist"), btn("📦 Прочее", "adm:more")],
        [btn("👁 Взгляд клиента", "adm:asclient")],
        [btn("◀ В меню", "main")],
    ]


def admin_more_rows():
    return [
        [btn("📊 Статистика", "adm:stats"), btn("📤 Excel", "adm:excel")],
        [btn("📢 Рассылка", "adm:broadcast"), btn("📇 Кто заходил", "adm:log")],
        [btn("🧹 Чистка", "adm:clean")],
        [btn("◀ Назад", "adm:panel")],
    ]


def send_excel(uid):
    try:
        import openpyxl
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Записи"
        ws.append(["Дата", "Время", "Услуга", "Длительность", "Цена", "Имя", "Телефон", "Статус", "Платформа", "Создано"])
        for b in load_bookings():
            ws.append([
                b.get("date"), b.get("time"), b.get("service"), b.get("duration"), b.get("price"),
                b.get("name"), b.get("phone"), b.get("status"), b.get("platform", "tg"), b.get("created"),
            ])
        path = BASE / "записи.xlsx"
        wb.save(path)
        api.send_file(uid, path, "📤 Excel-выгрузка записей")
    except Exception as e:
        log.error("excel error: %s", e)
        api.send(uid, f"⚠️ Не смог сделать Excel: {e}")


def do_broadcast(uid, msg):
    msg = (msg or "").strip()
    if not msg:
        api.send(uid, "📢 Напиши: /рассылка и текст через пробел")
        return
    seen = set()
    sent = 0
    for b in load_bookings():
        chat_id = b.get("chat_id")
        if not chat_id:
            continue
        key = (b.get("platform", "tg"), chat_id)
        if key in seen:
            continue
        seen.add(key)
        if b.get("platform") == "max":
            if api.send(chat_id, f"📢 Студия «{CFG['studio_name']}»:\n\n{msg}"):
                sent += 1
        else:
            tg_send(chat_id, f"📢 Студия «{CFG['studio_name']}»:\n\n{msg}")
            sent += 1
    api.send(uid, f"📢 Рассылка отправлена: {sent} из {len(seen)} клиентов")


def handle_admin_callback(cbid, uid, payload):
    if not is_admin(uid):
        api.answer(cbid, None, notification="⛔ Только для администратора")
        return
    if payload == "adm:panel":
        api.answer(cbid, "👑 Админ-панель", admin_menu_rows())
    elif payload in ("adm:list", "adm:dellist"):
        active = active_bookings()
        active.sort(key=lambda b: (b.get("date", ""), b.get("time", "")))
        del_btns = [btn(f"🗑 {i}", f"admdel:{b['id']}") for i, b in enumerate(active, 1)]
        rows = [del_btns[i:i + 5] for i in range(0, len(del_btns), 5)]
        rows.append([btn("↻ Обновить", "adm:list"), btn("◀ Назад", "adm:panel")])
        rows.append([btn("🗑 Удалить все", "admclearall")])
        api.answer(cbid, bookings_list_text(), rows)
    elif payload.startswith("admdel:"):
        bid = payload.split(":", 1)[1]
        b = next((x for x in load_bookings() if x.get("id") == bid), None)
        if not b:
            api.answer(cbid, None, notification="Запись не найдена")
            return
        d = date.fromisoformat(b["date"])
        api.answer(
            cbid,
            f"❓ Удалить запись?\n\n💅 {b.get('service', '')}\n📅 {fmt_date(d)} в {b.get('time', '')}\n"
            f"👤 {b.get('name', '')} · 📞 {b.get('phone', '')}",
            [[btn("✅ Удалить", f"admdelete:{bid}"), btn("↩ Нет", "adm:list")]],
        )
    elif payload.startswith("admdelete:"):
        bid = payload.split(":", 1)[1]
        bookings = load_bookings()
        target = next((x for x in bookings if x.get("id") == bid), None)
        if not target:
            api.answer(cbid, None, notification="Запись не найдена")
            return
        bookings = [x for x in bookings if x.get("id") != bid]
        save_bookings(bookings)
        log.info("BOOKING %s deleted by admin (MAX)", bid)
        api.answer(cbid, f"🗑 Запись удалена.\n\n{bookings_list_text()}", [[btn("◀ К записям", "adm:list")]])
    elif payload == "admclearall":
        n = len(active_bookings())
        api.answer(
            cbid,
            f"🧹 Удалить ВСЕ записи? ({n})",
            [[btn("✅ Да, удалить", "admcleary"), btn("↩ Нет", "adm:list")]],
        )
    elif payload == "admcleary":
        save_bookings([])
        log.info("ALL BOOKINGS DELETED by admin (MAX)")
        api.answer(cbid, "🧹 Все записи удалены.", [[btn("◀ К записям", "adm:list")]])
    elif payload == "adm:manual":
        api.answer(cbid, manual_list_text(), [[btn("➕ Добавить запись", "adm:add")], [btn("◀ Назад", "adm:panel")]])
    elif payload == "adm:add":
        states[uid] = {"step": "manual_add"}
        api.answer(
            cbid,
            "➕ Добавить запись\n\nНапиши в формате:\n"
            "ДД.ММ.ГГГГ ЧЧ:ММ | Имя | Услуга\n\n"
            "Пример: 15.12.2026 14:30 | Анна | Маникюр с покрытием ГЕЛЬ\n\n"
            "Отмена — /cancel",
            None,
        )
    elif payload == "adm:more":
        api.answer(cbid, "📦 Прочее", admin_more_rows())
    elif payload == "adm:stats":
        api.answer(cbid, stats_text(), [[btn("◀ Назад", "adm:more")]])
    elif payload == "adm:excel":
        api.answer(cbid, None, notification="📤 Готовлю Excel…")
        send_excel(uid)
    elif payload == "adm:broadcast":
        states[uid] = {"step": "broadcast_text"}
        api.answer(cbid, "📢 Напиши текст рассылки одним сообщением.\nОтмена — /cancel", None)
    elif payload == "adm:log":
        api.answer(cbid, log_text(), [[btn("◀ Назад", "adm:more")]])
    elif payload == "adm:clean":
        bookings = load_bookings()
        active = [b for b in bookings if b.get("status") != "cancelled" and not booking_is_past(b)]
        erased = len(bookings) - len(active)
        save_bookings(active)
        api.answer(
            cbid,
            f"🧹 История очищена. Удалено записей: {erased}\n\n{bookings_list_text()}",
            [[btn("◀ Назад", "adm:more")]],
        )
    elif payload == "adm:asclient":
        rows = client_menu_rows() + [[btn("◀ Назад в админку", "adm:panel")]]
        api.answer(cbid, f"✨ Студия «{CFG['studio_name']}» ✨\n\nВыбирай, что нужно 👇", rows)
    else:
        api.answer(cbid, None, notification="Неизвестная кнопка")


def handle_admin_decision(cbid, uid, payload):
    if not is_admin(uid):
        api.answer(cbid, None, notification="⛔ Только для администратора")
        return
    bid = payload.split(":", 1)[1]
    bookings = load_bookings()
    b = next((x for x in bookings if x.get("id") == bid), None)
    if not b:
        api.answer(cbid, None, notification="Запись не найдена")
        return
    if payload.startswith("ac:"):
        b["status"] = "confirmed"
        save_bookings(bookings)
        api.answer(cbid, f"✅ Запись подтверждена:\n{fmt_schedule_line(b)}", [[btn("◀ К записям", "adm:list")]])
        try:
            api.send(
                b["chat_id"],
                f"✅ Твоя запись подтверждена!\n\n💅 {b.get('service', '')}\n"
                f"📅 {fmt_date(date.fromisoformat(b['date']))} в {b.get('time', '')}\n\nЖдём тебя 💅",
            )
        except Exception as e:
            log.warning("confirm notify client failed: %s", e)
    else:
        b["status"] = "cancelled"
        save_bookings(bookings)
        api.answer(cbid, f"❌ Запись отменена:\n{fmt_schedule_line(b)}", [[btn("◀ К записям", "adm:list")]])
        try:
            api.send(
                b["chat_id"],
                f"❌ Запись на {fmt_date(date.fromisoformat(b['date']))} в {b.get('time', '')} "
                f"({b.get('service', '')}) отменена администратором.\nВыбери другое время — напиши /start",
            )
        except Exception as e:
            log.warning("cancel notify client failed: %s", e)


# ---------------- обработка ----------------

api = None
ME_AVATAR = None
uid_counter = {}


def greet(user_id):
    text = (
        f"✨ Привет! ✨\n"
        f"Я бот студии «{CFG['studio_name']}»\n"
        "──────────────\n"
        "💅 Прайс и услуги\n"
        "📅 Онлайн-запись\n"
        "📍 Адрес и контакты\n\n"
        "Выбирай, что нужно 👇"
    )
    api.send(user_id, text, menu_rows(), image_url=ME_AVATAR)


def handle_callback(upd):
    cb = upd.get("callback") or {}
    payload = cb.get("payload") or ""
    cbid = cb.get("callback_id")
    user = cb.get("user") or {}
    uid = user.get("user_id")
    if not uid:
        log.warning("callback without user: %s", upd)
        return
    track_user(user)
    global CURRENT_UID
    CURRENT_UID = uid
    st = states.get(uid)

    if payload.startswith("adm:"):
        handle_admin_callback(cbid, uid, payload)
        return
    if payload.startswith("ac:") or payload.startswith("ax:"):
        handle_admin_decision(cbid, uid, payload)
        return

    if payload == "main":
        states.pop(uid, None)
        api.answer(cbid, f"✨ Студия «{CFG['studio_name']}» ✨\n\nВыбирай, что нужно 👇", menu_rows())
    elif payload == "price":
        api.answer(cbid, "💅 Выбери раздел 👇", cats_rows("p"))
    elif payload == "book":
        api.answer(cbid, "📅 Запись онлайн\nСначала выбери раздел 👇", cats_rows("b"))
    elif payload == "contacts":
        api.answer(cbid, contacts_text(), contacts_rows())
    elif payload.startswith("back:"):
        mode = payload.split(":")[1]
        api.answer(cbid, "Выбери раздел 👇", cats_rows(mode))
    elif payload.startswith("catp:") or payload.startswith("catb:"):
        mode = "p" if payload.startswith("catp:") else "b"
        ci = int(payload.split(":")[1])
        cat = CATS[ci]
        n = len(cat["services"])
        if mode == "p":
            text = f"{cat_label(ci)}\nУслуг в разделе: {n}\n\nНажми на услугу — покажу детали 👇"
        else:
            text = f"{cat_label(ci)}\nУслуг в разделе: {n}\n\nВыбери услугу для записи 👇"
        rows = services_rows(ci, mode)
        if mode == "p":
            rows.insert(-1, [btn("📋 Прайс списком", f"list:{ci}")])
        api.answer(cbid, text, rows)
    elif payload.startswith("list:"):
        ci = int(payload.split(":")[1])
        cat = CATS[ci]
        lines = [f"{cat_label(ci)}", "──────────────"]
        for s in cat["services"]:
            lines.append(f"• {s['name']} — {s['price']} ({s['duration']})")
        api.answer(cbid, "\n".join(lines), [[btn("◀ Назад к разделу", f"catp:{ci}")]])
    elif payload.startswith("svcp:") or payload.startswith("svcb:"):
        mode = "p" if payload.startswith("svcp:") else "b"
        _, ci, si = payload.split(":")
        ci, si = int(ci), int(si)
        s = CATS[ci]["services"][si]
        if mode == "p":
            api.answer(
                cbid,
                svc_text(ci, si),
                [[btn("📅 Записаться", f"svcb:{ci}:{si}")], [btn("◀ Назад", f"catp:{ci}")]],
            )
        else:
            states[uid] = {"svc": s, "cat_i": ci, "svc_i": si, "step": "date"}
            api.answer(
                cbid,
                f"{svc_text(ci, si)}\n\n📅 Выбери дату 👇",
                calendar_rows(),
            )
    elif payload.startswith("d:"):
        if not st:
            api.answer(cbid, "Сессия устарела — напиши /start", menu_rows())
            return
        d = date.fromisoformat(payload.split(":", 1)[1])
        st["date"] = d
        st["step"] = "time"
        api.answer(cbid, f"📅 {fmt_date(d)}\n🕒 Выбери время 👇", time_rows(d))
    elif payload.startswith("t:"):
        if not st:
            api.answer(cbid, "Сессия устарела — напиши /start", menu_rows())
            return
        t = payload.split(":", 1)[1]
        if not slot_free(st["date"], t, dur_minutes(st["svc"]["duration"])):
            api.answer(cbid, f"⛔ Время {t} уже занято — выбери другое", time_rows(st["date"]))
            return
        st["time"] = t
        st["step"] = "name"
        api.answer(cbid, f"📅 {fmt_date(st['date'])}  🕒 {t}\n\n👤 Как тебя зовут? 👇", None)
    elif payload == "taken":
        api.answer(cbid, None, notification="⛔ Это время уже занято — выбери другое")
    elif payload == "custom":
        if not st:
            api.answer(cbid, "Сессия устарела — напиши /start", menu_rows())
            return
        st["step"] = "custom_time"
        api.answer(cbid, "🕒 Напиши удобное время в формате ЧЧ:ММ, например 14:30 👇", None)
    elif payload == "bcancel":
        states.pop(uid, None)
        api.answer(cbid, "Запись отменена. Начнём заново? 👇", menu_rows())
    elif payload == "confirm":
        if not st:
            api.answer(cbid, "Сессия устарела — напиши /start", menu_rows())
            return
        rec = {
            "id": "m" + datetime.now().strftime("%Y%m%d%H%M%S%f"),
            "created": datetime.now().isoformat(timespec="seconds"),
            "chat_id": uid,
            "username": user.get("username"),
            "first_name": user.get("first_name"),
            "last_name": user.get("last_name"),
            "service": st["svc"]["name"],
            "duration": st["svc"]["duration"],
            "price": st["svc"]["price"],
            "date": st["date"].isoformat(),
            "time": st["time"],
            "name": st["name"],
            "phone": st["phone"],
            "status": "new",
            "platform": "max",
            "admin_msgs": {},
        }
        if not store.try_book(rec, dur_minutes(st["svc"]["duration"])):
            api.answer(cbid, "⏰ Это время только что заняли — выбери другое", time_rows(st["date"]))
            return
        states.pop(uid, None)
        log.info("BOOKING %s: %s | %s | %s", rec["id"], rec["service"], rec["date"], rec["time"])
        text = summary(st) + "\n\n✅ Заявка отправлена! Мы скоро свяжемся с тобой 🥰"
        rows = [[btn("❌ Отменить", f"cx:{rec['id']}"), btn("🔄 Перенести", f"mv:{rec['id']}")]]
        api.answer(cbid, text, rows)
        notify_admins_new(rec)
    elif payload.startswith("cx:") or payload.startswith("mv:"):
        bid = payload.split(":", 1)[1]
        b = next((x for x in load_bookings() if x.get("id") == bid), None)
        if not b or b.get("status") == "cancelled":
            api.answer(cbid, "Запись не найдена или уже отменена", menu_rows())
            return
        if b.get("chat_id") != uid:
            api.answer(cbid, "⛔ Это не твоя запись", None, notification="⛔ Это не твоя запись")
            return
        d = date.fromisoformat(b["date"])
        if payload.startswith("cx:"):
            api.answer(
                cbid,
                f"❓ Точно отменить запись?\n\n💅 {b['service']}\n📅 {fmt_date(d)} в {b['time']}\n\nВремя снова станет свободным.",
                [[btn("✅ Да", f"cxy:{bid}"), btn("↩ Нет", f"cxn:{bid}")]],
            )
        else:
            api.answer(
                cbid,
                f"🔄 Перенести запись?\n\n💅 {b['service']}\n📅 {fmt_date(d)} в {b['time']}\n\nСтарое время освободится, ты выберешь новое.",
                [[btn("✅ Да", f"mvy:{bid}"), btn("↩ Нет", f"mvn:{bid}")]],
            )
    elif payload.startswith("cxn:") or payload.startswith("mvn:"):
        api.answer(cbid, "Хорошо, оставляем как есть 👍", menu_rows())
    elif payload.startswith("cxy:") or payload.startswith("mvy:"):
        bid = payload.split(":", 1)[1]
        bookings = load_bookings()
        b = next((x for x in bookings if x.get("id") == bid), None)
        if not b or b.get("status") == "cancelled":
            api.answer(cbid, "Запись не найдена или уже отменена", menu_rows())
            return
        if b.get("chat_id") != uid:
            api.answer(cbid, None, notification="⛔ Это не твоя запись")
            return
        b["status"] = "cancelled"
        if payload.startswith("mvy:"):
            b["moved"] = True
        save_bookings(bookings)
        log.info("BOOKING %s %s by client (MAX)", bid, "cancelled/moved")
        api.answer(cbid, "❌ Запись отменена.\nВремя снова свободно ✅", [[btn("◀ В меню", "main")]])
        notify_admins_request(b, "Я хочу отменить запись" if payload.startswith("cxy:") else "Я хочу перенести запись")
        if payload.startswith("mvy:"):
            found = None
            for ci, cat in enumerate(CATS):
                for si, s in enumerate(cat["services"]):
                    if s["name"] == b["service"]:
                        found = (ci, si)
                        break
                if found:
                    break
            if found:
                ci, si = found
                s = CATS[ci]["services"][si]
                states[uid] = {"svc": s, "cat_i": ci, "svc_i": si, "step": "date"}
                api.send(uid, f"{svc_text(ci, si)}\n\n🔄 Выбери новую дату 👇", calendar_rows())
            else:
                api.send(uid, "Напиши /start, чтобы записаться заново 🙂", menu_rows())


def handle_message(upd):
    msg = upd.get("message") or {}
    sender = msg.get("sender") or {}
    uid = sender.get("user_id")
    if not uid or sender.get("is_bot"):
        return
    track_user(sender)
    recipient = msg.get("recipient") or {}
    if recipient.get("chat_type") not in (None, "dialog"):
        return
    body = msg.get("body") or {}
    text = (body.get("text") or "").strip()
    global CURRENT_UID
    CURRENT_UID = uid
    st = states.get(uid)

    if text.lower() in ("/start", "start", "начать"):
        states.pop(uid, None)
        greet(uid)
        return
    if text.lower() in ("/id", "мой id", "id"):
        api.send(uid, f"Твой MAX ID: {uid}")
        return
    if text.lower() in ("/cancel", "отмена"):
        states.pop(uid, None)
        api.send(uid, "Отменено. 👇", menu_rows())
        return

    if text.startswith("/") and is_admin(uid):
        cmd_line = text[1:].strip()
        parts = cmd_line.split(None, 1)
        cmd = parts[0].lower() if parts else ""
        arg = parts[1] if len(parts) > 1 else ""
        if cmd in ("admin", "админ"):
            api.send(uid, "👑 Админ-панель", admin_menu_rows())
            return
        if cmd in ("записи", "bookings"):
            api.send(uid, bookings_list_text(), [[btn("↻ Обновить", "adm:list"), btn("◀ Назад", "adm:panel")]])
            return
        if cmd == "log":
            api.send(uid, log_text())
            return
        if cmd == "stats":
            api.send(uid, stats_text())
            return
        if cmd == "excel":
            send_excel(uid)
            return
        if cmd == "67":
            bookings = load_bookings()
            active = [b for b in bookings if b.get("status") != "cancelled" and not booking_is_past(b)]
            erased = len(bookings) - len(active)
            save_bookings(active)
            api.send(
                uid,
                f"🧹 История очищена. Удалено записей: {erased}\n\n{bookings_list_text()}",
                [[btn("◀ Назад", "adm:panel")]],
            )
            return
        if cmd == "рассылка":
            do_broadcast(uid, arg)
            return

    if st and st.get("step") == "broadcast_text":
        states.pop(uid, None)
        do_broadcast(uid, text)
        return

    if st and st.get("step") == "manual_add":
        parts = [p.strip() for p in text.split("|")]
        if len(parts) < 3:
            api.send(uid, "⚠️ Формат: ДД.ММ.ГГГГ ЧЧ:ММ | Имя | Услуга")
            return
        m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2})", parts[0])
        if not m:
            api.send(uid, "⚠️ Не понял дату/время. Формат: ДД.ММ.ГГГГ ЧЧ:ММ | Имя | Услуга")
            return
        dd, mm, yy, hh, mi = map(int, m.groups())
        try:
            d = date(yy, mm, dd)
        except ValueError:
            api.send(uid, "⚠️ Такой даты нет — проверь и напиши ещё раз.")
            return
        if not (0 <= hh <= 23 and 0 <= mi <= 59):
            api.send(uid, "⚠️ Проверь время (ЧЧ:ММ).")
            return
        rec = {
            "id": "m" + datetime.now().strftime("%Y%m%d%H%M%S%f"),
            "created": datetime.now().isoformat(timespec="seconds"),
            "chat_id": uid,
            "username": sender.get("username"),
            "first_name": sender.get("first_name"),
            "last_name": sender.get("last_name"),
            "service": parts[2] or "Услуга",
            "duration": "",
            "price": "",
            "date": d.isoformat(),
            "time": f"{hh:02d}:{mi:02d}",
            "name": parts[1] or "Клиент",
            "phone": "",
            "status": "new",
            "platform": "max",
            "manual": True,
            "admin_msgs": {},
        }
        bookings = load_bookings()
        bookings.append(rec)
        save_bookings(bookings)
        states.pop(uid, None)
        api.send(uid, "✅ Запись добавлена:\n" + fmt_schedule_line(rec), [[btn("📝 Ручные записи", "adm:manual")]])
        return

    if st and st.get("step") == "custom_time":
        if not re.fullmatch(r"\d{1,2}:\d{2}", text):
            api.send(uid, "⏰ Напиши время в формате ЧЧ:ММ, например 14:30 👇")
            return
        if not slot_free(st["date"], text, dur_minutes(st["svc"]["duration"])):
            api.send(uid, "⛔ Это время уже занято. Напиши другое время в формате ЧЧ:ММ 👇")
            return
        st["time"] = text
        st["step"] = "name"
        api.send(uid, "👤 Как тебя зовут? 👇")
        return
    if st and st.get("step") == "name":
        if len(text) > 60:
            api.send(uid, "Слишком длинно, напиши имя покороче 👇")
            return
        st["name"] = text
        st["step"] = "phone"
        api.send(uid, "📞 Номер телефона — чтобы мы могли связаться 👇")
        return
    if st and st.get("step") == "phone":
        digits = re.sub(r"\D", "", text)
        if not (10 <= len(digits) <= 12):
            api.send(uid, "🤔 Не похоже на номер. Напиши, например: +7 900 123-45-67 👇")
            return
        st["phone"] = text
        st["step"] = "confirm"
        api.send(
            uid,
            summary(st),
            [[btn("✅ Подтвердить запись", "confirm"), btn("❌ Отмена", "bcancel")]],
        )
        return

    api.send(uid, f"✨ Студия «{CFG['studio_name']}» ✨\n\nВыбирай, что нужно 👇", menu_rows())


def load_marker():
    try:
        return json.loads(MARKER_FILE.read_text(encoding="utf-8")).get("marker")
    except Exception:
        return None


def save_marker(m):
    try:
        MARKER_FILE.write_text(json.dumps({"marker": m}), encoding="utf-8")
    except Exception:
        pass


def main():
    global api, ME_AVATAR
    api = MaxApi(TOKEN)
    me = api.me()
    ME_AVATAR = me.get("full_avatar_url") or me.get("avatar_url")
    log.info("MAX-бот «%s» запущен: %s", me.get("name"), me.get("username"))

    marker = load_marker()
    while True:
        try:
            data = api.updates(marker)
            if not isinstance(data, dict) or "updates" not in data:
                log.warning("bad updates response: %s", str(data)[:300])
                time.sleep(3)
                continue
            if data.get("marker") is not None:
                marker = data["marker"]
                save_marker(marker)
            for upd in data.get("updates", []):
                try:
                    t = upd.get("update_type")
                    if t == "bot_started":
                        user = upd.get("user") or {}
                        track_user(user)
                        global CURRENT_UID
                        CURRENT_UID = user.get("user_id")
                        greet(user.get("user_id"))
                    elif t == "message_created":
                        handle_message(upd)
                    elif t == "message_callback":
                        handle_callback(upd)
                except Exception as e:
                    log.exception("update error: %s", e)
        except Exception as e:
            log.error("loop error: %s", e)
            time.sleep(3)


if __name__ == "__main__":
    main()
