"""Запис на прийом: вільні години з Google Календаря.

Як це працює
1. Пацієнт натискає «📅 Записатись» → місце → день → година. Показуємо лише вільне: робочі години (PLACES)
   мінус зайняте в календарі мінус заявки, які вже чекають на лікаря.
2. Лікар отримує картку «Підтвердити / Не підходить». Доки він не натисне, пацієнт бачить «заявка», а не «запис»:
   операцій і чергувань у календарі може не бути.
3. Після підтвердження подія з'являється в календарі «Робота», а пацієнт отримує адресу.

Доступ до календаря: calendar_script.gs (Google Apps Script), змінні CALENDAR_URL і CALENDAR_KEY на Railway.
Без них або при збої кнопка працює як раніше: телефон і «напишіть зручний час».
"""
import os
import sqlite3
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

KYIV_TZ = ZoneInfo("Europe/Kyiv")
DOCTOR_ID = 262491197
DB_PATH = os.environ.get("DB_PATH", "bot.db")
CALENDAR_URL = os.environ.get("CALENDAR_URL")
CALENDAR_KEY = os.environ.get("CALENDAR_KEY")

SLOT_MIN = 30
LEAD_HOURS = 3            # не пропонуємо час, до якого менше 3 годин
HORIZON_DAYS = 21
MAX_DAYS = 6              # скільки днів показуємо кнопками
CLOSED = {"01-01", "12-25"}  # місяць-день

# Робочі години. Дні: 0 = понеділок … 6 = неділя
PLACES = {
    "m": {"name": "МКЛ №11", "days": (0, 2, 4), "from": time(9, 0), "to": time(13, 0),
          "address": "вул. Нестеренка, 5а, 8 корпус, 1 поверх, ліве крило",
          "note": "Консультація безкоштовна, потрібне направлення від сімейного лікаря."},
    "o": {"name": "Onemed", "days": (2, 4), "from": time(15, 0), "to": time(19, 0),
          "address": "вул. Якова Бреуса, 26/2", "note": ""},
}
WEEKDAYS = ("пн", "вт", "ср", "чт", "пт", "сб", "нд")
PHONE = "0673283276"
FALLBACK = f"Для запису зателефонуйте: {PHONE}\nАбо напишіть зручний час — я передам лікарю."


# ── SQLite ───────────────────────────────────────────────────────────────

def _run(sql, args=()):
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS bookings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER, name TEXT, contact TEXT,
            place TEXT, start TEXT, status TEXT)""")
        # одну годину не можуть тримати двоє; підтверджені записи вже стоять у самому календарі
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS bookings_slot ON bookings(start)
                        WHERE status IN ('pending', 'saving')""")
        cur = conn.execute(sql, args)
        rows = cur.fetchall()
        conn.commit()
        return rows, cur.lastrowid, cur.rowcount
    finally:
        conn.close()


def get_booking(booking_id):
    rows, _, _ = _run("SELECT id, chat_id, name, contact, place, start, status FROM bookings WHERE id=?", (booking_id,))
    if not rows:
        return None
    b = dict(zip(("id", "chat_id", "name", "contact", "place", "start", "status"), rows[0]))
    b["start"] = datetime.fromisoformat(b["start"])
    return b


def set_status(booking_id, old, new):
    """True, якщо саме цей виклик змінив статус (захист від подвійного натискання)."""
    return _run("UPDATE bookings SET status=? WHERE id=? AND status=?", (new, booking_id, old))[2] == 1


def held_slots():
    rows, _, _ = _run("SELECT start FROM bookings WHERE status IN ('pending', 'saving')")
    return {datetime.fromisoformat(r[0]) for r in rows}


# ── Календар ─────────────────────────────────────────────────────────────

async def calendar_call(action, **data):
    async with httpx.AsyncClient(timeout=25, follow_redirects=True) as client:
        r = await client.post(CALENDAR_URL, json={"key": CALENDAR_KEY, "action": action, **data})
        r.raise_for_status()
        result = r.json()
    if result.get("error"):
        raise RuntimeError(result["error"])
    return result


def _ms(dt):
    return int(dt.timestamp() * 1000)


async def busy_times(now):
    result = await calendar_call("busy", start=_ms(now), end=_ms(now + timedelta(days=HORIZON_DAYS + 1)))
    return [(datetime.fromtimestamp(a / 1000, KYIV_TZ), datetime.fromtimestamp(b / 1000, KYIV_TZ))
            for a, b in result["busy"]]


def free_slots(place, busy, held, now):
    p, step = PLACES[place], timedelta(minutes=SLOT_MIN)
    out = []
    for i in range(HORIZON_DAYS + 1):
        day = now.date() + timedelta(days=i)
        if day.weekday() not in p["days"] or day.strftime("%m-%d") in CLOSED:
            continue
        t = datetime.combine(day, p["from"], KYIV_TZ)
        end = datetime.combine(day, p["to"], KYIV_TZ)
        while t + step <= end:
            if (t >= now + timedelta(hours=LEAD_HOURS) and t not in held
                    and not any(a < t + step and b > t for a, b in busy)):
                out.append(t)
            t += step
    return out


async def load_slots(place):
    now = datetime.now(KYIV_TZ)
    return free_slots(place, await busy_times(now), held_slots(), now)


# ── Екрани ───────────────────────────────────────────────────────────────

def when(dt):
    return f"{WEEKDAYS[dt.weekday()]} {dt:%d.%m} о {dt:%H:%M}"


def _rows(buttons, width):
    return [buttons[i:i + width] for i in range(0, len(buttons), width)]


def places_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🏥 МКЛ №11 (державна)", callback_data="bk:p:m")],
        [InlineKeyboardButton("🏥 Onemed (приватна)", callback_data="bk:p:o")],
    ])


def days_kb(place, slots):
    days = sorted({s.date() for s in slots})[:MAX_DAYS]
    buttons = [InlineKeyboardButton(f"{WEEKDAYS[d.weekday()]} {d:%d.%m}", callback_data=f"bk:d:{place}:{d:%Y%m%d}")
               for d in days]
    return InlineKeyboardMarkup(_rows(buttons, 3) + [[InlineKeyboardButton("← Інше місце", callback_data="bk:start")]])


def times_kb(place, slots):
    buttons = [InlineKeyboardButton(f"{s:%H:%M}", callback_data=f"bk:t:{place}:{s:%Y%m%d%H%M}") for s in slots]
    return InlineKeyboardMarkup(_rows(buttons, 4) + [[InlineKeyboardButton("← Інший день", callback_data=f"bk:p:{place}")]])


async def warn_doctor(bot, e):
    print(f"booking calendar failed: {type(e).__name__}")
    try:
        await bot.send_message(chat_id=DOCTOR_ID, text="⚠️ Запис: календар не відповідає. "
                               "Пацієнту показали телефон замість вільних годин.")
    except Exception:
        pass


async def show_start(query):
    """Натиснули «📅 Записатись» під відповіддю бота."""
    if not (CALENDAR_URL and CALENDAR_KEY):
        await query.message.reply_text(FALLBACK)
        return
    await query.message.reply_text("Де Вам зручніше пройти консультацію?", reply_markup=places_kb())


async def on_button(update, context):
    query = update.callback_query
    await query.answer()
    if context.bot_data["is_blacklisted"](query.message.chat.id):
        return
    parts = query.data.split(":")
    step = parts[1]
    if step == "start":
        await query.edit_message_text("Де Вам зручніше пройти консультацію?", reply_markup=places_kb())
        return
    place = parts[2]
    p = PLACES[place]
    try:
        slots = await load_slots(place)
    except Exception as e:
        await query.edit_message_text(FALLBACK)
        await warn_doctor(context.bot, e)
        return

    if step == "t":
        start = datetime.strptime(parts[3], "%Y%m%d%H%M").replace(tzinfo=KYIV_TZ)
        if start in slots and await request_slot(query, context, place, start):
            return
        slots = [s for s in slots if s != start]
        prefix = "Цей час щойно зайняли. "
    else:
        prefix = ""

    if not slots:
        await query.edit_message_text(f"{prefix}{p['name']}: найближчими тижнями вільних годин немає.\n\n{FALLBACK}",
                                      reply_markup=InlineKeyboardMarkup(
                                          [[InlineKeyboardButton("← Інше місце", callback_data="bk:start")]]))
        return
    if step == "d":
        day_slots = [s for s in slots if f"{s:%Y%m%d}" == parts[3]]
        if day_slots:
            d = day_slots[0]
            await query.edit_message_text(f"{p['name']}, {WEEKDAYS[d.weekday()]} {d:%d.%m}. Оберіть час:",
                                          reply_markup=times_kb(place, day_slots))
            return
        prefix = "На цей день вільного часу вже немає. "
    await query.edit_message_text(f"{prefix}{p['name']}. Оберіть день:", reply_markup=days_kb(place, slots))


# ── Заявка пацієнта ──────────────────────────────────────────────────────

async def request_slot(query, context, place, start):
    chat_id = query.message.chat.id
    user = query.from_user
    now = datetime.now(KYIV_TZ)
    rows, _, _ = _run("SELECT id FROM bookings WHERE chat_id=? AND status='confirmed'", (chat_id,))
    for (bid,) in rows:
        b = get_booking(bid)
        if b["start"] > now:
            await query.edit_message_text(f"Ви вже записані: {when(b['start'])}, {PLACES[b['place']]['name']}.\n"
                                          f"Щоб змінити час, напишіть сюди або зателефонуйте: {PHONE}")
            return True

    name = (context.bot_data["get_patient"](chat_id).get("name")
            or " ".join(filter(None, [user.first_name, user.last_name])) or "Пацієнт")
    contact = f"@{user.username}" if user.username else f"tg://user?id={user.id}"
    try:
        _, booking_id, _ = _run("INSERT INTO bookings (chat_id, name, contact, place, start, status) "
                                "VALUES (?,?,?,?,?,'pending')", (chat_id, name, contact, place, start.isoformat()))
    except sqlite3.IntegrityError:      # хтось встиг раніше
        return False
    try:
        card = await context.bot.send_message(
            chat_id=DOCTOR_ID,
            text=f"📅 ЗАЯВКА НА ЗАПИС\n{when(start)}, {PLACES[place]['name']}\n{name} ({contact})\n\n"
                 "↩️ Реплай = відповідь пацієнту",
            reply_markup=doctor_kb(booking_id))
        context.bot_data["save_relay"](card.message_id, chat_id, None)
    except Exception:
        set_status(booking_id, "pending", "cancelled")
        await query.edit_message_text(FALLBACK)
        return True
    # новий вибір замінює попередню заявку цього пацієнта
    _run("UPDATE bookings SET status='cancelled' WHERE chat_id=? AND status='pending' AND id<>?", (chat_id, booking_id))

    text = (f"Заявку прийнято: {when(start)}, {PLACES[place]['name']}.\n"
            "Андрій Ігорович підтвердить час, і я одразу напишу Вам сюди.\n\n"
            "Напишіть, будь ласка, прізвище та ім'я, номер телефону і що Вас турбує.")
    context.bot_data["add_history"](chat_id, "user", f"[обрав час для запису: {when(start)}, {PLACES[place]['name']}]")
    context.bot_data["add_history"](chat_id, "assistant", text)
    await query.edit_message_text(text)
    return True


# ── Рішення лікаря ───────────────────────────────────────────────────────

def doctor_kb(booking_id, force=False):
    yes = ("✅ Все одно підтвердити", "force") if force else ("✅ Підтвердити", "yes")
    return InlineKeyboardMarkup([[InlineKeyboardButton(yes[0], callback_data=f"bka:{yes[1]}:{booking_id}"),
                                  InlineKeyboardButton("❌ Не підходить", callback_data=f"bka:no:{booking_id}")]])


async def on_doctor_button(update, context):
    query = update.callback_query
    await query.answer()
    if query.from_user.id != DOCTOR_ID:
        return
    _, action, booking_id = query.data.split(":")
    b = get_booking(int(booking_id))
    if not b or b["status"] != "pending":
        await query.edit_message_text("Ця заявка вже неактуальна: її оброблено або пацієнт обрав інший час.")
        return
    p = PLACES[b["place"]]
    title = f"{when(b['start'])}, {p['name']}\n{b['name']} ({b['contact']})"

    if action == "no":
        if not set_status(b["id"], "pending", "declined"):
            return
        text = f"На жаль, {when(b['start'])} не вийде. Оберіть, будь ласка, інший час."
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("📅 Обрати інший час", callback_data="bk:start")]])
        await finish(query, context, b, text, kb, f"❌ Відхилено\n{title}")
        return

    # статус «saving» не дає двом швидким натисканням створити дві події
    if not set_status(b["id"], "pending", "saving"):
        return
    try:
        result = await calendar_call(
            "add", start=_ms(b["start"]), end=_ms(b["start"] + timedelta(minutes=SLOT_MIN)),
            title=f"🩺 Консультація: {b['name']}", location=f"{p['name']}, {p['address']}",
            description=f"Запис через Telegram-бота. Контакт: {b['contact']}", force=action == "force")
    except Exception as e:
        set_status(b["id"], "saving", "pending")
        print(f"booking add failed: {type(e).__name__}")
        await query.edit_message_text(f"⚠️ Не вдалося записати в календар, пацієнту нічого не надіслано. Спробуйте ще раз.\n{title}",
                                      reply_markup=doctor_kb(b["id"]))
        return
    if result.get("conflict"):
        set_status(b["id"], "saving", "pending")
        await query.edit_message_text(f"⚠️ На цей час у календарі вже щось є.\n{title}",
                                      reply_markup=doctor_kb(b["id"], force=True))
        return
    set_status(b["id"], "saving", "confirmed")
    text = (f"✅ Вас записано: {when(b['start'])}\n{p['name']}, {p['address']}\n"
            + (f"{p['note']}\n" if p["note"] else "")
            + "\nВізьміть, будь ласка, наявні знімки та виписки. Коли приїдете, напишіть сюди: Андрій Ігорович вийде і зустріне Вас.")
    await finish(query, context, b, text, None, f"✅ Підтверджено, подія в календарі\n{title}")


async def finish(query, context, b, text, kb, doctor_text):
    try:
        await context.bot.send_message(chat_id=b["chat_id"], text=text, reply_markup=kb)
        context.bot_data["add_history"](b["chat_id"], "assistant", text)
    except Exception:
        doctor_text += "\n⚠️ Повідомлення пацієнту не дійшло, напишіть йому самі."
    await query.edit_message_text(doctor_text)
