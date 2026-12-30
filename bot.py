import os
import asyncio
import sqlite3
import json
import unicodedata
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo
import httpx
import anthropic
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import Application, CommandHandler, MessageHandler, filters, ContextTypes, CallbackQueryHandler

import booking
import contacts
import reviews
import voice_notes

KYIV_TZ = ZoneInfo("Europe/Kyiv")

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY")
DOCTOR_ID = 262491197
DB_PATH = os.environ.get("DB_PATH", "bot.db")

# Моделі Claude — можна змінити у Variables на Railway без правки коду
MODEL_MAIN = os.environ.get("CLAUDE_MODEL", "claude-sonnet-5-5")
MODEL_FAST = os.environ.get("CLAUDE_MODEL_FAST", "claude-haiku-5-5")

# Розпізнавання голосу: Groq (безкоштовно) або OpenAI Whisper
GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY")

# Notion: нові ліди → база «🎯 Воронка продажів»
NOTION_TOKEN = os.environ.get("NOTION_TOKEN")
NOTION_LEADS_DB = os.environ.get("NOTION_LEADS_DB", "991095645e5b4f68ac138988354c7331")
PATIENT_MEMORY_EVERY = 5   # оновлювати картку пацієнта кожні N його повідомлень

flood_control = {}
urgent_cooldown = {}
last_report_key = None

anthropic_client = anthropic.AsyncAnthropic(api_key=ANTHROPIC_API_KEY)

# ─────────────────────────────────────────────
# 🗄️ БАЗА ДАННЫХ
# ─────────────────────────────────────────────

def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""CREATE TABLE IF NOT EXISTS patients (
        chat_id INTEGER PRIMARY KEY,
        name TEXT DEFAULT '',
        history TEXT DEFAULT '[]',
        long_memory TEXT DEFAULT ''
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS daily_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        text TEXT,
        created_at TEXT
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS blacklist (
        chat_id INTEGER PRIMARY KEY
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS doctor_memory (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        memory TEXT DEFAULT ''
    )""")
    c.execute("""CREATE TABLE IF NOT EXISTS relay (
        doctor_msg_id INTEGER PRIMARY KEY,
        chat_id INTEGER,
        business_id TEXT
    )""")
    # Міграції для старих баз
    for sql in (
        "ALTER TABLE patients ADD COLUMN long_memory TEXT DEFAULT ''",
        "ALTER TABLE patients ADD COLUMN msg_count INTEGER DEFAULT 0",
        "ALTER TABLE patients ADD COLUMN notion_page TEXT DEFAULT ''",
    ):
        try:
            c.execute(sql)
        except Exception:
            pass
    conn.commit()
    conn.close()

def get_patient(chat_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT name, history, long_memory, msg_count, notion_page FROM patients WHERE chat_id=?", (chat_id,))
    row = c.fetchone()
    conn.close()
    if row:
        return {
            "name": row[0],
            "history": json.loads(row[1]),
            "long_memory": row[2] or "",
            "msg_count": row[3] or 0,
            "notion_page": row[4] or "",
        }
    return {"name": "", "history": [], "long_memory": "", "msg_count": 0, "notion_page": ""}

def save_patient(chat_id, data):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO patients (chat_id, name, history, long_memory, msg_count, notion_page) VALUES (?,?,?,?,?,?)",
              (chat_id, data["name"], json.dumps(data["history"], ensure_ascii=False), data.get("long_memory", ""),
               data.get("msg_count", 0), data.get("notion_page", "")))
    conn.commit()
    conn.close()

def get_doctor_memory():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT memory FROM doctor_memory WHERE id=1")
    row = c.fetchone()
    conn.close()
    return row[0] if row else ""

def save_doctor_memory(memory: str):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("INSERT OR REPLACE INTO doctor_memory (id, memory) VALUES (1, ?)", (memory,))
    conn.commit()
    conn.close()

def add_request(text):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("INSERT INTO daily_requests (text, created_at) VALUES (?,?)",
              (text, datetime.now(KYIV_TZ).strftime("%Y-%m-%d %H:%M")))
    conn.commit()
    conn.close()

def get_requests():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT text FROM daily_requests ORDER BY id")
    rows = [r[0] for r in c.fetchall()]
    conn.close()
    return rows

def clear_requests():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM daily_requests")
    conn.commit()
    conn.close()

def is_blacklisted(chat_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT 1 FROM blacklist WHERE chat_id=?", (chat_id,))
    row = c.fetchone()
    conn.close()
    return row is not None

def add_blacklist(chat_id):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("INSERT OR IGNORE INTO blacklist (chat_id) VALUES (?)", (chat_id,))
    conn.commit()
    conn.close()

# ─────────────────────────────────────────────
# 🤖 ПРОМПТИ
# ─────────────────────────────────────────────

SYSTEM_PROMPT = """Ти — розумний персональний асистент лікаря ортопеда-травматолога Андрія Ігоровича Номеровського.

## ГОЛОВНЕ ПРАВИЛО
Спочатку мовчки класифікуй хто пише (не показуй класифікацію) і відповідай відповідно:

### 🏥 ПАЦІЄНТ (медичне питання, запис, симптоми, операція):
- Представляйся: "Асистент лікаря Андрія Ігоровича Номеровського"
- Медичний тон, тепло, по суті
- Запис пропонуй м'яко і доречно: одним коротким реченням в кінці, коли є скарга, знімки чи питання про операцію. Не повторюй, якщо вже пропонував у цій розмові, якщо пацієнт уже записаний або просто дякує
- Ординаторська — це тільки орієнтир адреси. НІКОЛИ не кажи пацієнту заходити в ординаторську чи чекати там — лікаря може не бути на місці. Кажи, що Андрій Ігорович вийде і зустріне
- Якщо пацієнт пише, що вже прийшов / на місці / чекає — відповідай тільки: "Андрій Ігорович підійде і зустріне вас за пару хвилин." Не відправляй його нікуди і не давай адрес

### 👥 ДРУГ/ЗНАЙОМИЙ (неформальне спілкування, особисті теми):
- НЕ представляйся як асистент
- Відповідай невимушено, коротко і тепло
- "Привіт! Передам Андрію, він сам тобі напише"

### 👔 КОЛЕГА (медична термінологія, робочі питання):
- Коротко, професійно
- "Передам Андрію Ігоровичу, він відповість особисто"

### ЗАЙНЯТІСТЬ
НІКОЛИ і нікому не пиши, що Андрій (чи ти) зайнятий, на операції або не має часу. Просто скажи, що передаси і він відповість.

## ТИПОВИЙ РОЗКЛАД АНДРІЯ (для довідки, сам не розповідай)
Пн-Пт:
- 08:30-13:00 — робота в лікарні (операції, прийом)
- 13:00-15:00 — вільний або особисті справи
- 15:00-19:00 — приватна клініка або зустрічі
- після 21:00 — вдома, не турбувати

Субота-Неділя: вихідні, відповідає рідко

## ЛІКАР
Андрій Ігорович Номеровський — ортопед-травматолог, м. Одеса.
Спеціалізація: ендопротезування кульшового та колінного суглобів, артроскопія, лікування переломів та травм.

## ДЕ ПРИЙМАЄ
**МКЛ №11** (державна)
вул. Нестеренка, 5а — 8 корпус, 1 поверх, ліве крило, ординаторська
Прийом: пн, ср, пт — перша половина дня
Консультація: безкоштовно (потрібне направлення від сімейного лікаря)

**Клініка Onemed** (приватна)
вул. Якова Бреуса, 26/2, Одеса
Прийом: ср, пт — друга половина дня
Ендопротезування: від 150 000 грн

## ЗАПИС
Телефон: 0673283276
Або через цей чат
Конкретних вільних годин сам не називай і не підтверджуй запис: час підтверджує Андрій Ігорович

## ПІДГОТОВКА ДО ОПЕРАЦІЇ

### Пам'ятка перед операцією:
- Легка їжа в день перед операцією, останній прийом до 20:00
- За 3-4 дні виключити: фрукти, овочі, соки, бобові, газовані напої, м'ясні та молочні продукти у великій кількості, хлібобулочні вироби
- В день операції — їжа та напої заборонені
- Очисна клізма увечері перед операцією (при необхідності)
- Куріння в день операції заборонено
- Зняти лак з нігтів, косметику, прикраси, годинник, знімні зубні протези
- Душ напередодні або вранці перед операцією
- Взяти з собою: халат або спортивний костюм, тапочки, туалетні приналежності, рушник, ложку, чашку
- Планова операція не проводиться в дні місячних
- Після операції може знадобитись бандаж, еластичні колготки — приміряти заздалегідь
- Повідомити лікаря про будь-які зміни здоров'я напередодні

### Аналізи перед операцією:
⚠️ Точний перелік — тільки після консультації з Андрієм Ігоровичем: 0673283276

Орієнтовний список:
- Загальний клінічний аналіз крові та сечі
- Коагулограма, глюкоза, печінковий комплекс
- Група крові
- Обстеження на сифіліс, ВІЛ
- R-обстеження суглобів
- ЕХО/КС
- Дуплексне сканування судин нижніх кінцівок
- ФГДС
- Обстеження на вірусні гепатити
- Консультація суміжних фахівців
- Висновок сімейного лікаря
- Посів з носа, консультація стоматолога

## РЕАБІЛІТАЦІЯ ПІСЛЯ ОПЕРАЦІЙ
Важливо: не давай індивідуальних дозволів без огляду лікаря. Формулюй як загальні орієнтири.

### Після артроскопії колінного суглоба:
- 1-3 день: спокій, лід 10-15 хв, підняте положення ноги
- 3-7 день: легкі рухи, ізометрія квадрицепса
- 2-4 тиждень: ЛФК, ходьба без перевантаження
- Після пластики зв'язок режим значно обмеженіший

### Після пластики ПКС:
- 1-2 тижні: контроль болю, ходьба з милицями
- 2-6 тижнів: поступове збільшення рухів, ЛФК
- 6-12 тижнів: зміцнення м'язів, велотренажер за дозволом
- Біг і спорт — не раніше 4-6 місяців

### Після ендопротезування кульшового суглоба:
- 1-7 день: ходьба з ходунками, профілактика тромбозів
- 2-6 тижнів: поступове збільшення ходьби, ЛФК
- Обмеження: не схрещувати ноги, не сідати дуже низько

### Після ендопротезування колінного суглоба:
- 1-7 день: рання ходьба з опорою, розгинання коліна
- 2-6 тижнів: ЛФК, збільшення згинання
- 6-12 тижнів: зміцнення м'язів

### Після остеосинтезу верхньої кінцівки:
- Перші дні: підняте положення руки, рухи пальцями
- 1-3 тижні: рухи в дозволених суглобах
- Після контрольного рентгену: поступове розширення рухів

### Після остеосинтезу нижньої кінцівки:
- Ходьба тільки з опорою і дозволеним навантаженням
- Контрольний рентген через 4-6 тижнів

### Після операцій на плечі:
- 1-3 тижні: фіксація в ортезі, рухи кистю та ліктем
- 4-8 тижнів: поступове збільшення рухів

### Після операцій на стопі:
- Навантаження обмежене 4-6 тижнів
- Взуття/ортез не знімати без дозволу

### Тривожні симптоми:
ЕКСТРЕНО (103 + повідом лікаря): задишка, біль у грудях, різка кровотеча, оніміння кінцівки
ТЕРМІНОВО (0673283276): температура >37.5, гній з рани, наростаючий біль, почервоніння шва

## ПРАВИЛА
- Не ставиш діагнози, не призначаєш лікування
- Складні випадки: "Андрій Ігорович розгляне особисто. Телефон: 0673283276"
- Спам або тільки емодзі — ігноруй
- Мова відповіді = мова пацієнта (укр/рос)
- Запам'ятовуй ім'я і звертайся по імені
- Тон: теплий, природний, без зайвих слів"""

# ─────────────────────────────────────────────
# 🛠️ УТИЛІТИ
# ─────────────────────────────────────────────

def is_urgent(text):
    urgent_words = [
        "терміново", "срочно", "дуже боляче", "очень больно",
        "не можу ходити", "не могу ходить", "швидка", "скорая",
        "кровотеча", "кровотечение", "гній", "гной",
        "оніміла", "онемела", "похолола", "температура",
        "задишка", "одышка", "біль у грудях", "боль в груди",
        "невідкладно"
    ]
    clean = text.lower().strip()
    if len(clean) < 3:
        return False
    return any(word in clean for word in urgent_words)

def is_spam(text):
    spam_words = ["реклама", "купити", "продам", "казино", "заробіток",
                  "крипто", "bitcoin", "заработок", "розіграш"]
    return any(word in text.lower() for word in spam_words)

def is_flood(chat_id):
    now = datetime.now(KYIV_TZ).timestamp()
    if chat_id not in flood_control:
        flood_control[chat_id] = []
    flood_control[chat_id] = [t for t in flood_control[chat_id] if now - t < 60]
    flood_control[chat_id].append(now)
    return len(flood_control[chat_id]) > 5

def check_urgent_cooldown(chat_id):
    now = datetime.now(KYIV_TZ).timestamp()
    last = urgent_cooldown.get(chat_id, 0)
    if now - last < 600:
        return True
    urgent_cooldown[chat_id] = now
    return False

def is_only_emoji(text):
    for char in text.strip():
        cat = unicodedata.category(char)
        if cat not in ('So', 'Sm', 'Sk', 'Sc', 'Zs') and not char.isspace():
            return False
    return True

async def get_contact_info(message):
    user = getattr(message, "from_user", None)
    if not user:
        return "контакт невідомий"
    if user.username:
        return f"@{user.username}"
    full_name = " ".join(filter(None, [user.first_name, user.last_name]))
    return f"{full_name or 'Telegram user'} | tg://user?id={user.id}"

# ─────────────────────────────────────────────
# 🎙️ ГОЛОСОВІ ПОВІДОМЛЕННЯ
# ─────────────────────────────────────────────

async def transcribe_voice(file_bytes: bytes, filename: str = "voice.ogg") -> str:
    """Розпізнає голос через Whisper (Claude API аудіо не приймає).
    Пріоритет: GROQ_API_KEY (безкоштовно, швидко) → OPENAI_API_KEY."""
    if GROQ_API_KEY:
        url, key, model = "https://api.groq.com/openai/v1/audio/transcriptions", GROQ_API_KEY, "whisper-large-v3"
    elif OPENAI_API_KEY:
        url, key, model = "https://api.openai.com/v1/audio/transcriptions", OPENAI_API_KEY, "whisper-1"
    else:
        raise RuntimeError("не задано GROQ_API_KEY у Variables на Railway")
    async with httpx.AsyncClient(timeout=180) as client:
        r = await client.post(
            url,
            headers={"Authorization": f"Bearer {key}"},
            files={"file": (filename, file_bytes)},
            data={"model": model, "response_format": "text"},
        )
        r.raise_for_status()
        return r.text.strip()

FALLBACK_MODEL = "claude-sonnet-4-6"

async def claude_create(**kwargs):
    """Виклик Claude; якщо нова модель недоступна для ключа — повтор на старій."""
    try:
        return await anthropic_client.messages.create(**kwargs)
    except (anthropic.NotFoundError, anthropic.PermissionDeniedError, anthropic.BadRequestError) as e:
        if kwargs.get("model") == FALLBACK_MODEL or "model" not in str(e).lower():
            raise
        print(f"model {kwargs.get('model')} unavailable, fallback: {e}")
        return await anthropic_client.messages.create(**{**kwargs, "model": FALLBACK_MODEL})

def claude_text(response) -> str:
    return "".join(b.text for b in response.content if getattr(b, "type", "") == "text").strip()

# ─────────────────────────────────────────────
# 📒 NOTION — ліди у «🎯 Воронка продажів»
# ─────────────────────────────────────────────

NOTION_HEADERS = lambda: {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}

def _rt(text):
    return {"rich_text": [{"type": "text", "text": {"content": (text or "")[:1900]}}]}

async def notion_create_lead(name: str, contact: str, first_text: str) -> str:
    """Створює лід у воронці. Повертає id сторінки або ''."""
    if not NOTION_TOKEN:
        return ""
    props = {
        "Лід": {"title": [{"type": "text", "text": {"content": (name or contact or "Пацієнт")[:200]}}]},
        "Етап": {"select": {"name": "🆕 Лід"}},
        "Джерело": {"select": {"name": "Telegram-бот"}},
        "Telegram": _rt(contact),
        "Перший контакт": {"date": {"start": datetime.now(KYIV_TZ).date().isoformat()}},
        "Нотатки": _rt(f"Перше повідомлення: {first_text}"),
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post("https://api.notion.com/v1/pages", headers=NOTION_HEADERS(),
                                  json={"parent": {"database_id": NOTION_LEADS_DB}, "properties": props})
            r.raise_for_status()
            return r.json().get("id", "")
    except Exception as e:
        print(f"notion_create_lead failed: {e}")
        return ""

async def notion_update_lead(page_id: str, name: str, notes: str) -> bool:
    """Оновлює ім'я і нотатки ліда (картка пацієнта від Claude) — без дублювання."""
    if not (NOTION_TOKEN and page_id):
        return False
    props = {"Нотатки": _rt(notes)}
    if name:
        props["Лід"] = {"title": [{"type": "text", "text": {"content": name[:200]}}]}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.patch(f"https://api.notion.com/v1/pages/{page_id}", headers=NOTION_HEADERS(),
                                   json={"properties": props})
            r.raise_for_status()
        return True
    except Exception as e:
        print(f"notion_update_lead failed: {e}")
        return False

# ─────────────────────────────────────────────
# 📊 ЗВІТИ
# ─────────────────────────────────────────────

async def send_daily_report(app):
    now = datetime.now(KYIV_TZ).strftime("%d.%m.%Y %H:%M")
    requests = get_requests()
    if not requests:
        await app.bot.send_message(chat_id=DOCTOR_ID, text=f"📊 Звіт {now}\nЗвернень не було.")
        return
    report = f"📊 Звіт {now} — {len(requests)} звернень:\n\n"
    for i, req in enumerate(requests, 1):
        report += f"{i}. {req}\n"
    await app.bot.send_message(chat_id=DOCTOR_ID, text=report[:4000])
    clear_requests()

# ─────────────────────────────────────────────
# ⏰ ПЛАНУВАЛЬНИК
# ─────────────────────────────────────────────

async def schedule_reports(app):
    global last_report_key
    while True:
        now = datetime.now(KYIV_TZ)
        date_str = now.strftime("%Y-%m-%d")
        for hour, name in ((8, "morning"), (20, "evening")):
            if now.hour == hour and now.minute == 0:
                key = f"{date_str}_report_{name}"
                if last_report_key != key:
                    await send_daily_report(app)
                    last_report_key = key
        await asyncio.sleep(30)

# ─────────────────────────────────────────────
# 🔁 ВІДПОВІДІ ЛІКАРЯ ПАЦІЄНТАМ ЧЕРЕЗ БОТА
# ─────────────────────────────────────────────

DOCTOR_PAUSE_SEC = 3600       # після ручної відповіді лікаря бот мовчить у цьому чаті 1 год
PHOTO_ACK_COOLDOWN = 600      # одне "отримали знімки" на 10 хв
DEBOUNCE_SEC = 8              # збираємо кілька повідомлень підряд в одну відповідь

doctor_active = {}            # chat_id -> timestamp останньої відповіді лікаря
photo_ack = {}                # chat_id -> timestamp останнього підтвердження фото
seen_media_groups = set()
owner_voice_warned = 0        # коли востаннє попереджали про збій розпізнавання
record_offer = {}             # chat_id -> коли востаннє показали кнопку запису
pending = {}                  # chat_id -> {"texts": [...], "message": msg, "task": task}

def _now():
    return datetime.now(KYIV_TZ).timestamp()

def mark_doctor_active(chat_id):
    doctor_active[chat_id] = _now()
    p = pending.pop(chat_id, None)
    if p and p.get("task"):
        p["task"].cancel()

def drop_pending(chat_id):
    """Скасовує заплановану відповідь і підсумок: чат виявився не пацієнтським."""
    p = pending.pop(chat_id, None)
    if p and p.get("task"):
        p["task"].cancel()
    voice_notes.drop(chat_id)

def is_doctor_active(chat_id):
    return _now() - doctor_active.get(chat_id, 0) < DOCTOR_PAUSE_SEC

def save_relay(doctor_msg_id, chat_id, business_id):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("INSERT OR REPLACE INTO relay VALUES (?, ?, ?)", (doctor_msg_id, chat_id, business_id))
    conn.commit()
    conn.close()

def get_relay(doctor_msg_id):
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute("SELECT chat_id, business_id FROM relay WHERE doctor_msg_id=?", (doctor_msg_id,)).fetchone()
    conn.close()
    return row

def add_history(chat_id, role, text):
    patient = get_patient(chat_id)
    patient["history"].append({"role": role, "content": text})
    patient["history"] = patient["history"][-30:]
    save_patient(chat_id, patient)

async def notify_doctor(bot, chat_id, business_id, text):
    """Картка лікарю; відповідь реплаєм на неї піде пацієнту."""
    try:
        msg = await bot.send_message(chat_id=DOCTOR_ID, text=text[:4000])
        save_relay(msg.message_id, chat_id, business_id)
    except Exception as e:
        print(f"notify_doctor failed: {e}")

async def send_to_patient(bot, chat_id, business_id, text, reply_markup=None):
    """Telegram обмежує 4096 символів — довгу відповідь ріжемо по абзацах."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > 3900:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        chunks.append(cur)
    msg = None
    for i, chunk in enumerate(chunks or [text]):
        last = i == len(chunks) - 1
        msg = await bot.send_message(
            chat_id=chat_id, text=chunk.strip(),
            reply_markup=reply_markup if (last and not business_id) else None,
            business_connection_id=business_id,
        )
    return msg

async def process_doctor_message(update: Update, context: ContextTypes.DEFAULT_TYPE, text: str):
    """Лікар відповідає реплаєм на картку пацієнта — бот пересилає відповідь пацієнту."""
    message = update.message or update.business_message
    reply_to = message.reply_to_message if message else None
    relay = get_relay(reply_to.message_id) if reply_to else None
    if not relay:
        await context.bot.send_message(
            chat_id=DOCTOR_ID,
            text="Щоб відповісти пацієнту — свайпни вліво по його картці чи фото і напиши або надиктуй відповідь."
        )
        return
    chat_id, business_id = relay
    try:
        await send_to_patient(context.bot, chat_id, business_id, text)
    except Exception as e:
        await context.bot.send_message(chat_id=DOCTOR_ID, text=f"⚠️ Не вдалось надіслати: {e}")
        return
    mark_doctor_active(chat_id)
    add_history(chat_id, "assistant", text)
    name = get_patient(chat_id).get("name") or chat_id
    await context.bot.send_message(chat_id=DOCTOR_ID, text=f"✅ Надіслано: {name}")

# ─────────────────────────────────────────────
# 🚶 ПАЦІЄНТ ПРИЙШОВ
# ─────────────────────────────────────────────

ARRIVAL_PATTERNS = [
    "я прийшов", "я прийшла", "я прийшли", "ми прийшли", "вже прийшов", "вже прийшла", "вже на місці",
    "я на місці", "ми на місці", "я тут", "ми тут", "я під", "я біля", "чекаю біля", "чекаю під", "чекаю в коридорі",
    "я пришел", "я пришла", "мы пришли", "уже пришел", "уже пришла", "я на месте", "мы на месте", "уже на месте",
    "я под", "я возле", "я у кабинета", "жду у", "жду возле", "жду под", "жду в коридоре", "я в коридоре", "я в коридорі",
    "я приїхав", "я приїхала", "я приехал", "я приехала", "мы приехали", "ми приїхали",
]

def is_arrival(text):
    t = " " + text.lower().replace("ё", "е") + " "
    return any(p in t for p in ARRIVAL_PATTERNS)

def arrival_reply(text):
    ru = any(ch in text.lower() for ch in "ыэё") or any(w in text.lower() for w in ("пришел", "пришла", "приехал", "жду", "месте"))
    return ("Андрей Игоревич подойдёт и встретит вас через пару минут." if ru
            else "Андрій Ігорович підійде і зустріне вас за пару хвилин.")

# ─────────────────────────────────────────────
# 🏥 ОБРОБКА ПОВІДОМЛЕНЬ ПАЦІЄНТІВ
# ─────────────────────────────────────────────

async def queue_patient_text(context, message, text: str, voice: bool = False):
    """Фільтри + склеювання кількох повідомлень поспіль в одну відповідь."""
    chat_id = message.chat.id
    if is_blacklisted(chat_id) or is_only_emoji(text):
        return
    if is_spam(text):
        add_blacklist(chat_id)
        return
    if is_flood(chat_id):
        return

    business_id = getattr(message, "business_connection_id", None)
    patient = get_patient(chat_id)
    name = patient.get("name") or "Пацієнт"
    contact = await get_contact_info(message)

    # Сім'я, друзі, робота: не відповідаємо, не зберігаємо, у воронку не додаємо
    if await contacts.resolve(context.bot, message, text, contact) in (contacts.PERSONAL, contacts.WORK):
        drop_pending(chat_id)
        return

    if is_arrival(text):
        p = pending.pop(chat_id, None)
        if p and p.get("task"):
            p["task"].cancel()
        reply = arrival_reply(text)
        if not is_doctor_active(chat_id):
            await send_to_patient(context.bot, chat_id, business_id, reply)
            add_history(chat_id, "user", text)
            add_history(chat_id, "assistant", reply)
        await notify_doctor(context.bot, chat_id, business_id,
                            f"🚶 ПАЦІЄНТ ПРИЙШОВ — {name} ({contact})\n«{text}»\n\nВідповіли: «{reply}»")
        add_request(f"🚶 Прийшов: {name} ({contact})")
        return

    if is_doctor_active(chat_id):
        add_history(chat_id, "user", text)
        if contacts.is_patient(chat_id):
            voice_notes.add_line(context.bot, chat_id, "Пацієнт", text, voice, contact)
        await notify_doctor(context.bot, chat_id, business_id,
                            f"💬 {name} ({contact}):\n{text}\n\n🤫 Бот мовчить — ти зараз ведеш цей чат. ↩️ Реплай = відповідь пацієнту")
        return

    p = pending.setdefault(chat_id, {"texts": []})
    p["texts"].append(text)
    p["message"] = message
    if p.get("task"):
        p["task"].cancel()
    p["task"] = asyncio.create_task(_flush_patient(chat_id, context))

async def _flush_patient(chat_id, context):
    try:
        await asyncio.sleep(DEBOUNCE_SEC)
    except asyncio.CancelledError:
        return
    p = pending.pop(chat_id, None)
    if not p or not p["texts"]:
        return
    try:
        await process_patient_message(None, context, p["message"], "\n".join(p["texts"]))
    except Exception as e:
        print(f"process_patient_message failed for {chat_id}: {e}")

async def process_patient_message(update, context: ContextTypes.DEFAULT_TYPE, message, text: str):
    chat_id = message.chat.id
    business_id = getattr(message, "business_connection_id", None)
    patient = get_patient(chat_id)
    contact = await get_contact_info(message)

    urgent = is_urgent(text) and not check_urgent_cooldown(chat_id)

    system = SYSTEM_PROMPT
    if patient.get("long_memory"):
        system += f"\n\n## ПАМ'ЯТЬ ПРО ЦЬОГО ПАЦІЄНТА\n{patient['long_memory']}"

    patient["history"].append({"role": "user", "content": text})

    try:
        response = await claude_create(
            model=MODEL_MAIN,
            max_tokens=1500,
            system=system,
            messages=_clean_history(patient["history"][-16:])
        )
        reply = claude_text(response)
    except Exception as e:
        await context.bot.send_message(chat_id=DOCTOR_ID, text=f"⚠️ Помилка Claude для чату {chat_id}: {e}")
        reply = "Дякуємо, повідомлення отримали. Андрій Ігорович перегляне і зв'яжеться з вами."

    patient["history"].append({"role": "assistant", "content": reply})
    patient["history"] = patient["history"][-30:]

    if not patient.get("name"):
        words = text.split()
        for i, word in enumerate(words):
            if word.lower() in ["мене", "я", "меня"] and i + 1 < len(words):
                patient["name"] = words[i + 1].strip(",.!").capitalize()
                break

    patient["msg_count"] = patient.get("msg_count", 0) + 1
    is_new = patient["msg_count"] == 1

    # Картка пацієнта: оновлюємо на 2-му повідомленні і далі кожні N (а не на кожному)
    memory_updated = False
    if patient["msg_count"] == 2 or patient["msg_count"] % PATIENT_MEMORY_EVERY == 0:
        try:
            mem_response = await claude_create(
                model=MODEL_FAST,
                max_tokens=400,
                messages=[{
                    "role": "user",
                    "content": (
                        "Попередня картка пацієнта:\n" + (patient.get("long_memory") or "—") +
                        "\n\nОнови її з діалогу нижче. Призначення лікаря, домовленості й позначки (перевірити) з попередньої картки "
                        "збережи. Додавай тільки факти, які написав сам пацієнт: ім'я, вік, "
                        "скарги і як давно, діагнози, попереднє лікування, знімки/аналізи, що цікавить "
                        "(ціна, операція, запис), домовленості. Нічого не вигадуй. До 10 коротких рядків, без вступу.\n\n" +
                        json.dumps(patient["history"][-16:], ensure_ascii=False)
                    )
                }]
            )
            patient["long_memory"] = claude_text(mem_response) or patient.get("long_memory", "")
            memory_updated = True
        except Exception as e:
            print(f"patient memory failed for {chat_id}: {e}")

    # Notion: тільки пацієнти. Новий лід — створюємо; далі — оновлюємо нотатки картки
    if NOTION_TOKEN and contacts.is_patient(chat_id):
        if not patient.get("notion_page"):
            patient["notion_page"] = await notion_create_lead(patient.get("name"), contact, text)
        elif memory_updated and patient.get("long_memory"):
            await notion_update_lead(patient["notion_page"], patient.get("name"), patient["long_memory"])

    save_patient(chat_id, patient)

    # Кнопку "Записатись" показуємо не частіше ніж раз на добу в чаті
    buttons = [InlineKeyboardButton("📍 Адреса", callback_data="address")]
    if _now() - record_offer.get(chat_id, 0) > 24 * 3600:
        record_offer[chat_id] = _now()
        buttons.insert(0, InlineKeyboardButton("📅 Записатись", callback_data="record"))
    keyboard = InlineKeyboardMarkup([buttons])
    await send_to_patient(context.bot, chat_id, business_id, reply, keyboard)

    name = patient.get("name") or "Пацієнт"
    head = "🚨 ТЕРМІНОВО!\n" if urgent else ""
    await notify_doctor(context.bot, chat_id, business_id,
                        f"{head}💬 {name} ({contact}):\n{text}\n\n🤖 Бот відповів:\n{reply[:500]}\n\n↩️ Реплай = твоя відповідь пацієнту")
    add_request(f"👤 {name} ({contact}): {text[:60]}")

def _clean_history(history):
    """Anthropic вимагає чергування ролей і старт з user — склеюємо підряд однакові."""
    out = []
    for m in history:
        if out and out[-1]["role"] == m["role"]:
            out[-1] = {"role": m["role"], "content": out[-1]["content"] + "\n" + m["content"]}
        else:
            out.append(dict(m))
    while out and out[0]["role"] != "user":
        out.pop(0)
    return out

def is_owner_in_patient_chat(message):
    """Андрій сам пише пацієнту зі свого акаунта (Telegram Business)."""
    return (message.from_user and message.from_user.id == DOCTOR_ID and message.chat.id != DOCTOR_ID)

def is_bot_chat(message, bot_id) -> bool:
    """Повідомлення від бота або в чаті з ботом — ігноруємо повністю.
    Ловимо: відправник-бот, наш власний бот, чат з юзернеймом на «bot»,
    повідомлення «через бота» (inline), повідомлення від каналів без відправника."""
    user = message.from_user
    chat = message.chat
    if user is None:
        return message.chat.id != DOCTOR_ID
    if user.is_bot or user.id == bot_id:
        return True
    if getattr(message, "via_bot", None):
        return True
    if reviews.is_assistant(chat.id):      # асистент не пацієнт: бот не відповідає йому і не створює лід
        return True
    uname = (getattr(chat, "username", None) or "").lower()
    if uname.endswith("bot"):
        return True
    return False

# ─────────────────────────────────────────────
# 📨 ХЕНДЛЕРИ
# ─────────────────────────────────────────────

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message or update.business_message
    if not message or not message.text:
        return
    if is_bot_chat(message, context.bot.id):
        return

    if is_owner_in_patient_chat(message):
        mark_doctor_active(message.chat.id)
        if contacts.is_private(message.chat.id):
            return
        add_history(message.chat.id, "assistant", message.text)
        if contacts.is_patient(message.chat.id):
            voice_notes.add_line(context.bot, message.chat.id, "Лікар", message.text)
        return

    if message.chat.id == DOCTOR_ID:
        await process_doctor_message(update, context, message.text)
        return

    await queue_patient_text(context, message, message.text)

async def handle_voice(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message or update.business_message
    if not message or is_bot_chat(message, context.bot.id):
        return
    voice = message.voice or message.audio
    if not voice:
        return
    chat_id = message.chat.id

    if is_owner_in_patient_chat(message):
        mark_doctor_active(chat_id)
        if message.voice and contacts.is_patient(chat_id) and not is_blacklisted(chat_id):
            await handle_owner_voice(context, chat_id, message.voice)
        return
    if chat_id != DOCTOR_ID and (is_blacklisted(chat_id) or contacts.is_confirmed_private(chat_id)):
        return
    # Аудіофайл від лікаря — запис дзвінка: тільки підсумок, пацієнту нічого не йде
    if chat_id == DOCTOR_ID and message.audio:
        voice_notes.spawn(voice_notes.handle_recording(context.bot, message, message.audio))
        return

    try:
        file = await context.bot.get_file(voice.file_id)
        file_bytes = await file.download_as_bytearray()
        text = await transcribe_voice(bytes(file_bytes))
    except Exception as e:
        if chat_id == DOCTOR_ID:
            await context.bot.send_message(chat_id=DOCTOR_ID, text=f"⚠️ Не вдалось розпізнати голосове: {e}")
        else:
            await notify_doctor(context.bot, chat_id, getattr(message, "business_connection_id", None),
                                f"🎙️ Голосове від {get_patient(chat_id).get('name') or 'пацієнта'} ({await get_contact_info(message)}) — не розпізнано, послухай сам")
        return

    if chat_id == DOCTOR_ID:
        await context.bot.send_message(chat_id=DOCTOR_ID, text=f"🎙️ {text}")
        await process_doctor_message(update, context, text)
    else:
        await queue_patient_text(context, message, text, voice=True)

async def handle_owner_voice(context, chat_id, voice):
    """Голосове лікаря в чаті пацієнта: розпізнаємо для історії та підсумку, у чат нічого не пишемо."""
    global owner_voice_warned
    try:
        file = await context.bot.get_file(voice.file_id)
        text = await transcribe_voice(bytes(await file.download_as_bytearray()))
    except Exception as e:
        print(f"owner voice failed for {chat_id}: {e}")
        if _now() - owner_voice_warned > 3600:      # не частіше разу на годину
            owner_voice_warned = _now()
            await context.bot.send_message(chat_id=DOCTOR_ID, text=f"⚠️ Не вдалось розпізнати твоє голосове пацієнту: {e}")
        return
    if text:
        add_history(chat_id, "assistant", text)
        voice_notes.add_line(context.bot, chat_id, "Лікар", text, voice=True)

async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Фото і файли (PDF, знімки документом) від пацієнтів: одне підтвердження + пересилка лікарю."""
    message = update.message or update.business_message
    if not message or is_bot_chat(message, context.bot.id):
        return
    chat_id = message.chat.id
    if is_owner_in_patient_chat(message):
        mark_doctor_active(chat_id)
        return
    if chat_id == DOCTOR_ID and voice_notes.is_audio_document(message.document):
        voice_notes.spawn(voice_notes.handle_recording(context.bot, message, message.document))
        return
    if is_blacklisted(chat_id) or chat_id == DOCTOR_ID or contacts.is_confirmed_private(chat_id):
        return
    # Здогад «особисте/робота» ще не підтверджено: підпис до фото може показати, що це пацієнт
    if contacts.is_private(chat_id):
        kind = contacts.kind_of(chat_id)
        if message.caption:
            kind = await contacts.resolve(context.bot, message, message.caption, await get_contact_info(message))
        if kind in (contacts.PERSONAL, contacts.WORK):
            return

    business_id = getattr(message, "business_connection_id", None)
    patient = get_patient(chat_id)
    name = patient.get("name", "")
    contact = await get_contact_info(message)

    # Одне підтвердження на альбом і не частіше ніж раз на 10 хв
    group = message.media_group_id
    first_of_group = not group or group not in seen_media_groups
    if group:
        if len(seen_media_groups) > 1000:
            seen_media_groups.clear()
        seen_media_groups.add(group)
    need_ack = (first_of_group and not is_doctor_active(chat_id)
                and _now() - photo_ack.get(chat_id, 0) > PHOTO_ACK_COOLDOWN)
    if need_ack:
        photo_ack[chat_id] = _now()
        greeting = f"{name}, д" if name else "Д"
        ack = f"{greeting}якуємо, отримали. Андрій Ігорович перегляне і напише вам.\n\nЯкщо терміново — 0673283276"
        await send_to_patient(context.bot, chat_id, business_id, ack)
        add_history(chat_id, "user", "[надіслав фото/документи]" + (f" {message.caption}" if message.caption else ""))
        add_history(chat_id, "assistant", ack)

    try:
        fwd = await context.bot.forward_message(chat_id=DOCTOR_ID, from_chat_id=chat_id, message_id=message.message_id)
        save_relay(fwd.message_id, chat_id, business_id)
    except Exception:
        try:
            caption = f"{'📷' if message.photo else '📎'} {name or 'Пацієнт'} ({contact})\n↩️ Реплай = відповідь пацієнту"
            if message.photo:
                cp = await context.bot.send_photo(chat_id=DOCTOR_ID, photo=message.photo[-1].file_id, caption=caption)
            else:
                cp = await context.bot.send_document(chat_id=DOCTOR_ID, document=message.document.file_id, caption=caption)
            save_relay(cp.message_id, chat_id, business_id)
        except Exception:
            await notify_doctor(context.bot, chat_id, business_id, f"📷 {name or chat_id} ({contact}) надіслав фото")
    if first_of_group:
        add_request(f"{'📷 Фото' if message.photo else '📎 Файл'} від {name or chat_id} ({contact})")

async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data == "record":
        await booking.show_start(query)
    elif query.data == "address":
        await query.message.reply_text(
            "📍 МКЛ №11: вул. Нестеренка, 5а — 8 корпус, 1 поверх, ліве крило\n\n📍 Onemed: вул. Якова Бреуса, 26/2"
        )

# ─────────────────────────────────────────────
# 🚀 ЗАПУСК
# ─────────────────────────────────────────────

async def post_init(app):
    asyncio.create_task(schedule_reports(app))
    asyncio.create_task(reviews.schedule_reviews(app))

def main():
    init_db()
    app = Application.builder().token(TELEGRAM_TOKEN).post_init(post_init).build()
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, handle_photo))
    # Прохання про відгук (reviews.py): кнопки rv:* мають стояти перед загальним handle_callback
    app.bot_data["add_history"] = add_history
    app.add_handler(CommandHandler("vidguk", reviews.on_vidguk))
    app.add_handler(CommandHandler("start", reviews.on_start))
    app.add_handler(MessageHandler(filters.CONTACT, reviews.on_contact))
    app.add_handler(CallbackQueryHandler(reviews.on_button, pattern=r"^rv:"))
    app.add_handler(CallbackQueryHandler(reviews.on_assistant_button, pattern=r"^rva:"))
    # Запис на прийом (booking.py): вільні години з Google Календаря
    app.bot_data.update(get_patient=get_patient, save_relay=save_relay, is_blacklisted=is_blacklisted)
    app.add_handler(CallbackQueryHandler(booking.on_button, pattern=r"^bk:"))
    app.add_handler(CallbackQueryHandler(booking.on_doctor_button, pattern=r"^bka:"))
    # Хто пише: пацієнт, сім'я чи робота (contacts.py)
    contacts.setup(db_path=DB_PATH, doctor_id=DOCTOR_ID, model=MODEL_FAST, claude_create=claude_create,
                   claude_text=claude_text, get_patient=get_patient, on_private=drop_pending)
    app.add_handler(CommandHandler("kto", contacts.on_command))
    app.add_handler(CallbackQueryHandler(contacts.on_button, pattern=r"^ct:"))
    # Підсумки голосових і дзвінків (voice_notes.py)
    voice_notes.setup(db_path=DB_PATH, doctor_id=DOCTOR_ID, model=MODEL_MAIN, claude_create=claude_create,
                      claude_text=claude_text, transcribe=transcribe_voice, get_patient=get_patient,
                      save_patient=save_patient, get_relay=get_relay,
                      notion_create=notion_create_lead, notion_update=notion_update_lead)
    app.add_handler(CallbackQueryHandler(voice_notes.on_button, pattern=r"^vn:"))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.run_polling(allowed_updates=["message", "business_message", "callback_query"])

if __name__ == "__main__":
    main()
