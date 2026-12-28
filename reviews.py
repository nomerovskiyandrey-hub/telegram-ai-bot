"""Прохання про відгук у Google на 30-й день після операції.

Як це працює
1. Щобудня о 10:00 бот читає базу «👤 Пацієнти» в Notion і знаходить тих, у кого минуло 30 днів після операції.
   За 3 дні до цього нагадує подзвонити кожному і спитати, як справи.
2. На кожного лікар отримує картку. Без його натискання пацієнту нічого не йде.
3. Якщо пацієнт раніше відкрив чат із ботом (QR-код при виписці), бот надсилає прохання сам.
   Інакше картка дає готовий текст і кнопки Telegram та WhatsApp з уже вписаним повідомленням.
4. Після надсилання у «Відгук» з'являється «🙏 Попросили».

Правила Google: просимо всіх, а не лише задоволених; нічого не пропонуємо за відгук.
Тому скарга чи ускладнення лише відкладає прохання на 14 днів, а не скасовує його.

Хто отримує картки
Асистент, щойно відкриє посилання ?start=asystent (іншу людину лікар підтверджує кнопкою); до того сам лікар.
Про скаргу, яку позначив асистент, лікар дізнається одразу. Повернути картки собі: /vidguk sobi.

Вимкнути повністю: змінна REVIEW_REQUESTS=off на Railway.
"""
import asyncio
import html
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from telegram.error import BadRequest, Forbidden
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, ReplyKeyboardRemove

KYIV_TZ = ZoneInfo("Europe/Kyiv")
DOCTOR_ID = 262491197
# Telegram ID асистента задано на Railway: репозиторій публічний, тому в коді його немає
APPROVED_ASSISTANT_ID = int(os.environ.get("ASSISTANT_ID") or 0)
DB_PATH = os.environ.get("DB_PATH", "bot.db")
NOTION_TOKEN = os.environ.get("NOTION_TOKEN")
PATIENTS_DB = os.environ.get("NOTION_PATIENTS_DB", "ca1522b41d11434fb8415efbd158c326")
ENABLED = os.environ.get("REVIEW_REQUESTS", "on").lower() != "off"

ASK_AFTER_DAYS = 30
CALL_BEFORE_DAYS = 3      # нагадування подзвонити; якщо випало на вихідні, прийде в понеділок
POSTPONE_DAYS = 14
REPEAT_CARD_DAYS = 7      # картку без відповіді показуємо ще раз через тиждень
MAX_CARDS_PER_DAY = 5
RUN_HOUR = 10
ASSISTANT_PAYLOAD = "asystent"
START_PAYLOAD = "pislya"  # t.me/<бот>?start=pislya — посилання під QR-кодом при виписці

# Формат Google «write a review»: одразу відкриває форму відгуку на профілі лікаря
REVIEW_URL = "https://www.google.com/maps/place//data=!4m3!3m2!1s0x40c631006cefdef5:0x2d8e063cad7e991f!12e1"

REVIEW_TEXT = (
    "Добрий день! Це Андрій Ігорович Номеровський. Дякую, що довірили мені своє лікування.\n\n"
    "Якщо маєте хвилину, напишіть, будь ласка, чесний відгук у Google: що було добре, а що варто покращити. "
    "Він допоможе іншим людям обрати лікаря.\n"
    f"{REVIEW_URL}\n\n"
    "Якщо Вас щось турбує, напишіть або зателефонуйте мені: 067 328 32 76."
)

# Той самий текст, коли надсилає асистент зі свого телефону
ASSISTANT_TEXT = (REVIEW_TEXT
                  .replace("Це Андрій Ігорович Номеровський. Дякую, що довірили мені своє лікування.",
                           "Я асистент лікаря Андрія Ігоровича Номеровського. Дякуємо, що довірили нам своє лікування.")
                  .replace("напишіть або зателефонуйте мені: 067", "зателефонуйте лікарю: 067"))

ASKED, REFUSED = "🙏 Попросили", "✋ Відмова"
READY = {"✅ Контроль", "🎯 Завершено"}
# Дата операції давно минула, а статус ще «до операції»: картку треба уточнити
STALE = {"🧪 Аналізи", "📋 Підготовка", "📑 Готовий до комісії", "📅 Дату підтверджено", "🏥 Операція"}


# ── SQLite ───────────────────────────────────────────────────────────────

def _db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("CREATE TABLE IF NOT EXISTS review_state (page_id TEXT PRIMARY KEY, state TEXT, next_on TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS review_links (phone TEXT PRIMARY KEY, chat_id INTEGER)")
    conn.execute("CREATE TABLE IF NOT EXISTS review_meta (key TEXT PRIMARY KEY, value TEXT)")
    return conn


def _read(sql, args=()):
    conn = _db()
    row = conn.execute(sql, args).fetchone()
    conn.close()
    return row


def _write(sql, args):
    conn = _db()
    conn.execute(sql, args)
    conn.commit()
    conn.close()


def get_state(page_id):
    return _read("SELECT state, next_on FROM review_state WHERE page_id=?", (page_id,)) or ("", "")


def set_state(page_id, state, next_on=""):
    _write("INSERT OR REPLACE INTO review_state VALUES (?,?,?)", (page_id, state, next_on))


def phone_key(phone):
    """Останні 9 цифр: +380 67…, 067… і 80 67… — один номер."""
    digits = re.sub(r"\D", "", phone or "")
    return digits[-9:] if len(digits) >= 9 else ""


def linked_chat(phone):
    key = phone_key(phone)
    row = _read("SELECT chat_id FROM review_links WHERE phone=?", (key,)) if key else None
    return row[0] if row else None


# ── Хто отримує картки ───────────────────────────────────────────────────

def assistant_id():
    row = _read("SELECT value FROM review_meta WHERE key='assistant'")
    return int(row[0]) if row and row[0] else None


def set_assistant(chat_id):
    _write("INSERT OR REPLACE INTO review_meta VALUES ('assistant', ?)", (str(chat_id or ""),))


def is_assistant(chat_id):
    return chat_id is not None and chat_id == assistant_id()


def recipient():
    return assistant_id() or DOCTOR_ID


def text_for(chat_id):
    return REVIEW_TEXT if chat_id == DOCTOR_ID else ASSISTANT_TEXT


async def deliver(bot, text, **kw):
    """Асистенту, а якщо він заблокував бота — лікарю, щоб нічого не загубилося."""
    to = recipient()
    try:
        await bot.send_message(chat_id=to, text=text, **kw)
    except Forbidden:
        if to == DOCTOR_ID:
            raise
        await bot.send_message(chat_id=DOCTOR_ID, text="⚠️ Асистент недоступний у Telegram, картка для Вас:\n\n" + text, **kw)


# ── Notion ───────────────────────────────────────────────────────────────

def _headers():
    return {"Authorization": f"Bearer {NOTION_TOKEN}", "Notion-Version": "2022-06-28",
            "Content-Type": "application/json"}


def parse_card(page):
    p = page["properties"]
    title = "".join(t.get("plain_text", "") for t in (p.get("ПІБ") or {}).get("title", [])).strip()
    op = ((p.get("Дата операції") or {}).get("date") or {}).get("start")
    return {
        "id": page["id"].replace("-", ""),
        "num": ((p.get("ID") or {}).get("unique_id") or {}).get("number"),
        "name": title,
        "phone": (p.get("Телефон") or {}).get("phone_number") or "",
        "status": ((p.get("Статус") or {}).get("select") or {}).get("name", ""),
        "op": date.fromisoformat(op[:10]) if op else None,
        "reviews": [o["name"] for o in (p.get("Відгук") or {}).get("multi_select", [])],
        "question": bool((p.get("Питання до Андрія") or {}).get("checkbox")),
        "inpatient": bool((p.get("У відділенні") or {}).get("checkbox")),
    }


async def fetch_cards():
    """Усі картки з датою операції і порожнім «Відгук»."""
    flt = {"and": [{"property": "Дата операції", "date": {"is_not_empty": True}},
                   {"property": "Відгук", "multi_select": {"is_empty": True}}]}
    cards, cursor = [], None
    async with httpx.AsyncClient(timeout=30) as client:
        while True:
            body = {"filter": flt, "page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            r = await client.post(f"https://api.notion.com/v1/databases/{PATIENTS_DB}/query",
                                  headers=_headers(), json=body)
            r.raise_for_status()
            data = r.json()
            cards += [parse_card(x) for x in data["results"]]
            cursor = data.get("next_cursor")
            if not data.get("has_more"):
                return cards


async def fetch_card(page_id):
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.get(f"https://api.notion.com/v1/pages/{page_id}", headers=_headers())
        r.raise_for_status()
        return parse_card(r.json())


async def add_review_mark(card, mark):
    names = card["reviews"] + ([mark] if mark not in card["reviews"] else [])
    async with httpx.AsyncClient(timeout=20) as client:
        r = await client.patch(f"https://api.notion.com/v1/pages/{card['id']}", headers=_headers(),
                               json={"properties": {"Відгук": {"multi_select": [{"name": n} for n in names]}}})
        r.raise_for_status()


# ── Відбір ───────────────────────────────────────────────────────────────

def sort_cards(cards, today):
    """→ (можна просити, треба уточнити картку, термін настане протягом 14 днів)."""
    due, fix, soon = [], [], []
    for c in sorted(cards, key=lambda c: c["op"]):
        days = (today - c["op"]).days
        if ASK_AFTER_DAYS - 14 <= days < ASK_AFTER_DAYS and c["status"] in READY | STALE:
            soon.append(c)
        elif days < ASK_AFTER_DAYS:
            continue
        elif c["status"] in STALE:
            fix.append((c, "дата операції минула, а статус ще старий"))
        elif c["status"] not in READY:
            continue                       # «Зв'язатися», «Архів» тощо — не прооперовані
        elif c["inpatient"] or c["question"]:
            fix.append((c, "стоїть «У відділенні» або «Питання до Андрія»"))
        elif not phone_key(c["phone"]):
            fix.append((c, "немає телефону"))
        else:
            due.append(c)
    return due, fix, soon


def should_show(card, today):
    state, next_on = get_state(card["id"])
    if state in ("asked", "refused"):
        return False
    return not next_on or today.isoformat() >= next_on


def call_due(cards, today):
    """Кому подзвонити перед проханням. Дзвонимо всім, а не лише задоволеним."""
    return [c for c in cards
            if ASK_AFTER_DAYS - CALL_BEFORE_DAYS <= (today - c["op"]).days < ASK_AFTER_DAYS
            and c["status"] in READY | STALE and should_show(c, today) and not call_reminded(c["id"])]


def call_reminded(page_id):
    return bool(_read("SELECT 1 FROM review_meta WHERE key=?", (f"call:{page_id}",)))


def label(card):
    num = f"№{card['num']}" if card["num"] else "Картка"
    return f"{num} {card['name']}".strip()


# ── Нагадування подзвонити ───────────────────────────────────────────────

def build_call(card, today):
    ask_on = card["op"] + timedelta(days=ASK_AFTER_DAYS)
    key = phone_key(card["phone"])
    text = (f"📞 {label(card)}, {'+380' + key if key else 'телефону в картці немає'}\n"
            f"Подзвоніть і спитайте, як почувається: з {ask_on:%d.%m} можна просити про відгук.")
    if card["status"] in STALE:
        text += f"\n\nУ картці ще статус «{card['status']}». Якщо операція була, поставте «✅ Контроль», інакше прохання не прийде."
    return text, InlineKeyboardMarkup([
        [InlineKeyboardButton("✅ Подзвонили, скарг немає", callback_data=f"rv:called:{card['id']}")],
        [InlineKeyboardButton("⏸ Є скарга: через 14 днів", callback_data=f"rv:later:{card['id']}")]])


# ── Картка лікарю ────────────────────────────────────────────────────────

def build_card(card, today, prefill=True):
    days = (today - card["op"]).days
    pid = card["id"]
    head = f"⭐ <b>{html.escape(label(card))}</b>\n{days}-й день після операції. Просимо про відгук?"
    if not call_reminded(pid):
        head += "\nСпершу подзвоніть і спитайте, як почувається."
    later = [InlineKeyboardButton("⏸ Є скарга: через 14 днів", callback_data=f"rv:later:{pid}")]
    no = [InlineKeyboardButton("✋ Пацієнт відмовився", callback_data=f"rv:no:{pid}")]
    if linked_chat(card["phone"]):
        text = head + "\n\nПацієнт має чат із ботом, тож надішлю сам."
        rows = [[InlineKeyboardButton("✅ Надіслати", callback_data=f"rv:send:{pid}")], later, no]
    else:
        phone = "380" + phone_key(card["phone"])
        message = text_for(recipient())
        q = f"?text={quote(message)}" if prefill else ""
        text = (head + f"\n\n📞 +{phone}\nНатисніть на текст, щоб скопіювати його для Viber:\n\n"
                f"<code>{html.escape(message)}</code>")
        rows = [[InlineKeyboardButton("Telegram", url=f"https://t.me/+{phone}{q}"),
                 InlineKeyboardButton("WhatsApp", url=f"https://wa.me/{phone}{q}")],
                [InlineKeyboardButton("✅ Я надіслав", callback_data=f"rv:done:{pid}")], later, no]
    return text, InlineKeyboardMarkup(rows)


async def send_card(bot, card, today):
    for prefill in (True, False):          # якщо Telegram не прийме довге посилання, шлемо кнопки без тексту
        text, kb = build_card(card, today, prefill)
        try:
            await deliver(bot, text, reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
            return
        except BadRequest:
            if not prefill:
                raise


async def run_daily(bot, today):
    """Картки на сьогодні; по понеділках ще й список карток, які треба дописати."""
    cards = await fetch_cards()
    for c in call_due(cards, today):
        text, kb = build_call(c, today)
        await deliver(bot, text, reply_markup=kb)
        _write("INSERT OR REPLACE INTO review_meta VALUES (?,?)", (f"call:{c['id']}", today.isoformat()))
    due, fix, _ = sort_cards(cards, today)
    shown = [c for c in due if should_show(c, today)][:MAX_CARDS_PER_DAY]
    for c in shown:
        await send_card(bot, c, today)
        set_state(c["id"], "shown", (today + timedelta(days=REPEAT_CARD_DAYS)).isoformat())
    if fix and today.weekday() == 0:
        await deliver(bot, fix_text(fix))
    return len(shown)


def fix_text(fix):
    lines = [f"• {label(c)}: {why}" for c, why in fix[:20]]
    return "📝 Не можу попросити про відгук, поки картку в Notion не оновлено:\n" + "\n".join(lines)


async def schedule_reviews(app):
    if not (ENABLED and NOTION_TOKEN):
        print("reviews: вимкнено")
        return
    while True:
        try:
            now = datetime.now(KYIV_TZ)
            today = now.date()
            last = _read("SELECT value FROM review_meta WHERE key='last_run'")
            # будні, з 10:00 до 19:59; дату запуску зберігаємо, тож перезапуск не дублює картки
            if now.weekday() < 5 and RUN_HOUR <= now.hour < 20 and (not last or last[0] != today.isoformat()):
                _write("INSERT OR REPLACE INTO review_meta VALUES ('last_run', ?)", (today.isoformat(),))
                await run_daily(app.bot, today)
        except Exception as e:
            print(f"reviews failed: {e}")
            try:
                await app.bot.send_message(chat_id=DOCTOR_ID, text=error_text(e))
            except Exception:
                pass
        await asyncio.sleep(60)


def error_text(e):
    code = getattr(getattr(e, "response", None), "status_code", None)
    if code in (401, 403, 404):
        return ("⚠️ Запити на відгук: бот не бачить базу «👤 Пацієнти». У Notion відкрийте базу → «•••» → "
                "Connections і додайте підключення бота.")
    return f"⚠️ Запити на відгук сьогодні не спрацювали: {str(e)[:200]}"


# ── Кнопки на картці ─────────────────────────────────────────────────────

async def on_button(update, context):
    query = update.callback_query
    who_pressed = query.from_user.id
    if who_pressed != DOCTOR_ID and not is_assistant(who_pressed):
        await query.answer()
        return
    await query.answer()
    _, action, pid = query.data.split(":")
    today = datetime.now(KYIV_TZ).date()
    if get_state(pid)[0] in ("asked", "refused"):
        await query.edit_message_reply_markup(None)
        return
    try:
        card = await fetch_card(pid)
    except Exception as e:
        await context.bot.send_message(chat_id=who_pressed, text=error_text(e))
        return
    who = label(card)

    if action == "called":
        await query.edit_message_text(f"✅ {who}: подзвонили, скарг немає")
        return
    if action == "later":
        until = today + timedelta(days=POSTPONE_DAYS)
        set_state(pid, "later", until.isoformat())
        await query.edit_message_text(f"⏸ {who}: нагадаю {until:%d.%m}")
        if who_pressed != DOCTOR_ID:
            await context.bot.send_message(chat_id=DOCTOR_ID,
                                           text=f"⚠️ {who}, {card['phone'] or 'без телефону'}: асистент позначив скаргу. "
                                                f"Прохання про відгук відкладено до {until:%d.%m}.")
        return
    if ASKED in card["reviews"]:                      # уже попросив асистент
        set_state(pid, "asked")
        await query.edit_message_text(f"✅ {who}: уже просили раніше")
        return

    if action == "send":
        chat_id = linked_chat(card["phone"])
        if not chat_id:
            await context.bot.send_message(chat_id=who_pressed, text=f"⚠️ {who}: чату з ботом немає, не надіслано")
            return
        try:
            await context.bot.send_message(chat_id=chat_id, text=REVIEW_TEXT, disable_web_page_preview=True)
        except Exception as e:
            await context.bot.send_message(chat_id=who_pressed, text=f"⚠️ {who}: не надіслано ({str(e)[:150]})")
            return
        remember = context.application.bot_data.get("add_history")
        if remember:
            remember(chat_id, "assistant", REVIEW_TEXT)

    mark, state = (REFUSED, "refused") if action == "no" else (ASKED, "asked")
    set_state(pid, state)
    done = {"send": "прохання надіслано", "done": "позначено, що попросили", "no": "більше не проситиму"}[action]
    try:
        await add_review_mark(card, mark)
    except Exception as e:
        print(f"reviews: Notion mark failed: {e}")
        done += ". ⚠️ У Notion не записалося, позначте «Відгук» вручну"
    await query.edit_message_text(f"{'✋' if action == 'no' else '✅'} {who}: {done}")


# ── /vidguk для лікаря й асистента ───────────────────────────────────────────────────

async def on_vidguk(update, context):
    """Огляд без жодних надсилань пацієнтам + зразок повідомлення тому, хто спитав."""
    me = update.effective_chat.id
    if me != DOCTOR_ID and not is_assistant(me):
        return
    if me == DOCTOR_ID and (context.args or [""])[0] == "sobi":
        set_assistant(None)
        await context.bot.send_message(chat_id=me, text="Картки знову приходитимуть Вам.")
        return
    today = datetime.now(KYIV_TZ).date()
    try:
        due, fix, soon = sort_cards(await fetch_cards(), today)
    except Exception as e:
        await context.bot.send_message(chat_id=me, text=error_text(e))
        return
    due = [c for c in due if get_state(c["id"])[0] not in ("asked", "refused")]
    lines = [f"⭐ Можна просити зараз: {len(due)}"] + [f"• {label(c)}" for c in due[:20]]
    lines += [f"\n📅 Термін настане за 14 днів: {len(soon)}"]
    lines += [f"• {label(c)}: {c['op'] + timedelta(days=ASK_AFTER_DAYS):%d.%m}" for c in soon[:20]]
    if me == DOCTOR_ID:
        lines.insert(0, "👤 Картки отримує " + ("асистент\n" if assistant_id() else "лікар, асистента ще не підключено\n"))
    if fix:
        lines += ["", fix_text(fix)]
    await context.bot.send_message(chat_id=me, text="\n".join(lines)[:4000])
    await context.bot.send_message(chat_id=me, text="👇 Так виглядає повідомлення для пацієнта:")
    await context.bot.send_message(chat_id=me, text=text_for(recipient()), disable_web_page_preview=True)


# ── QR-код при виписці ───────────────────────────────────────────────────

async def on_start(update, context):
    """t.me/<бот>?start=pislya: пацієнт сам відкриває чат і ділиться номером."""
    if update.effective_chat.type != "private":
        return
    payload = (context.args or [""])[0]
    if payload == ASSISTANT_PAYLOAD:
        await ask_doctor_about_assistant(update, context)
        return
    if payload != START_PAYLOAD:
        return
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=("Добрий день! Це асистент лікаря Андрія Ігоровича Номеровського.\n\n"
              "Сюди можна писати питання після операції. Приблизно через місяць ми також попросимо Вас "
              "про відгук. Щоб ми знайшли Вашу картку, натисніть кнопку внизу."),
        reply_markup=ReplyKeyboardMarkup([[KeyboardButton("📱 Поділитися номером", request_contact=True)]],
                                         resize_keyboard=True, one_time_keyboard=True))


async def ask_doctor_about_assistant(update, context):
    """Посилання може відкрити будь-хто, тому асистента підтверджує лікар."""
    user = update.effective_user
    if user.id == DOCTOR_ID:
        await context.bot.send_message(chat_id=DOCTOR_ID, text="Це посилання для асистента: перешліть його йому.")
        return
    if is_assistant(user.id):
        await context.bot.send_message(chat_id=user.id, text="Ви вже підключені. Список на зараз: /vidguk")
        return
    name = " ".join(filter(None, [user.first_name, user.last_name]))
    if user.id == APPROVED_ASSISTANT_ID:
        set_assistant(user.id)
        await context.bot.send_message(chat_id=user.id, text=ASSISTANT_GUIDE)
        await context.bot.send_message(chat_id=DOCTOR_ID,
                                       text=f"✅ Асистента підключено: {name}. Картки й нагадування приходитимуть йому, "
                                            "а про скарги бот напише Вам. Повернути собі: /vidguk sobi")
        return
    nick = f" (@{user.username})" if user.username else ""
    await context.bot.send_message(
        chat_id=DOCTOR_ID,
        text=f"👤 {name}{nick} просить доступ асистента. Бачитиме імена й телефони пацієнтів, яких треба попросити про відгук. Це Ваш асистент?",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Так, підключити", callback_data=f"rva:yes:{user.id}")],
                                           [InlineKeyboardButton("Ні", callback_data=f"rva:no:{user.id}")]]))
    await context.bot.send_message(chat_id=user.id, text="Дякую! Чекаємо, поки лікар підтвердить доступ.")


async def on_assistant_button(update, context):
    query = update.callback_query
    await query.answer()
    if query.from_user.id != DOCTOR_ID:
        return
    _, action, uid = query.data.split(":")
    if action != "yes":
        await query.edit_message_text("Доступ не надано.")
        return
    set_assistant(int(uid))
    await query.edit_message_text("✅ Асистента підключено. Картки й нагадування приходитимуть йому, а про скарги бот напише Вам. "
                                  "Повернути собі: /vidguk sobi")
    await context.bot.send_message(chat_id=int(uid), text=ASSISTANT_GUIDE)


ASSISTANT_GUIDE = (
    "✅ Вас підключено. У будні о 10:00 сюди приходитимуть картки пацієнтів.\n\n"
    "📞 Нагадування: подзвоніть і спитайте, як почувається. Є скарга — натисніть «Є скарга», лікар дізнається одразу.\n\n"
    "⭐ Прохання про відгук: надішліть пацієнту готовий текст і натисніть «Я надіслав».\n\n"
    "Просимо всіх, не лише задоволених, і нічого не пропонуємо за відгук: такі правила Google.\n\n"
    "Побачили новий відгук? Поставте «⭐ Google Maps» у картці пацієнта в Notion. Список на зараз: /vidguk"
)


async def on_contact(update, context):
    message = update.message
    if not message or message.chat.type != "private" or message.chat.id in (DOCTOR_ID, assistant_id()):
        return
    contact = message.contact
    if contact.user_id != message.from_user.id:       # чужий контакт не прив'язуємо
        return
    _write("INSERT OR REPLACE INTO review_links VALUES (?,?)", (phone_key(contact.phone_number), message.chat.id))
    await context.bot.send_message(chat_id=message.chat.id, text="Дякуємо, записали. Якщо буде питання, пишіть сюди.",
                                   reply_markup=ReplyKeyboardRemove())
    name = " ".join(filter(None, [contact.first_name, contact.last_name]))
    await deliver(
        context.bot,
        f"📱 {name}, +{contact.phone_number.lstrip('+')}: відкрив чат із ботом. Перевірте, що цей номер є в картці в Notion.")
