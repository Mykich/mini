import uvicorn
from datetime import datetime
import traceback
import json # Добавь в самый верх файла, если еще нет
import re
import requests
import os
import time

# Час у таблиці та в логах — київський (Render працює в UTC, звідси -2 години).
# На Windows (локальний запуск) TZ не чіпаємо: там CRT не розуміє "Europe/Kyiv".
if os.name != "nt":
    if not os.environ.get("TZ"):
        os.environ["TZ"] = "Europe/Kyiv"
    time.tzset()

import asyncio
import logging
from functools import wraps

# Локальная разработка: подхватываем .env, если установлен python-dotenv.
# На Render/в проде переменные окружения задаются в панели проекта, .env не нужен.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass
from fastapi.staticfiles import StaticFiles

from fastapi import APIRouter, FastAPI, HTTPException, Body, Depends, Header, Response, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import html
import uuid
from security import require_tg_user, price_cart, PRICE_DATA
from slots import pickup_slots, BRING_MYSELF, OTHER_TIME
import abonement
from assistant import brain
import hashlib
import hmac
from typing import Optional, Any
import gspread
from oauth2client.service_account import ServiceAccountCredentials
app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    # Mini App на GitHub Pages + сайт на власному домені (сайт читає GET /api/prices).
    # Інші адреси — через змінну ALLOWED_ORIGINS (через кому); якщо вона задана, замінює цей список.
    allow_origins=[o.strip() for o in os.getenv(
        "ALLOWED_ORIGINS",
        "https://mykich.github.io,https://pralnyavdoma.com.ua,https://www.pralnyavdoma.com.ua",
    ).split(",") if o.strip()],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
# === Уведомление клиенту ===
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")

if not TELEGRAM_TOKEN:
    print("⚠️ TELEGRAM_TOKEN не знайдено в змінних середовища! Повідомлення в Telegram не відправлятимуться.")
if not ADMIN_CHAT_ID:
    print("⚠️ ADMIN_CHAT_ID не знайдено в змінних середовища! Адмін не отримуватиме сповіщення.")

# === АИ Асистент ===
# Один «мозок» для бота і Mini App: assistant/brain.py (Gemini + база знань assistant/knowledge + catalog/prices.json).


def bot_ai_signature() -> str:
    """Підпис запитів бота до /api/ai/bot. Бот і API знають той самий TELEGRAM_TOKEN, тож окремий секрет не потрібен."""
    return hmac.new(TELEGRAM_TOKEN.encode(), b"pralnya-ai-bot", hashlib.sha256).hexdigest() if TELEGRAM_TOKEN else ""


QUICK_STATUSES = ["🧺 В роботі", "🚚 Доставляється", "✅ Виконано", "❌ Скасовано"]


def quick_status_markup(order_id: str) -> dict:
    """Кнопки статусів під «Нове замовлення» для адміна. Натискання обробляє бот (той самий TELEGRAM_TOKEN)."""
    btn = lambda i: {"text": QUICK_STATUSES[i], "callback_data": f"qs:{i}:{order_id}"}  # noqa: E731
    return {"inline_keyboard": [[btn(0), btn(1)], [btn(2), btn(3)]]}


def send_tg_message(chat_id, text, reply_markup=None):
    """Функция для отправки сообщений через Telegram API"""
    if not chat_id or not TELEGRAM_TOKEN:
        return
        
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML" # Позволяет использовать <b>жирный</b> текст и <i>курсив</i>
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
    try:
        response = requests.post(url, json=payload, timeout=10)
        if not response.ok:
            print(f"⚠️ Ошибка отправки ТГ: {response.text}")
    except Exception as e:
        print(f"⚠️ Ошибка сети при отправке ТГ: {e}")

# ==========================================
def retry_google_api(max_retries=3):
    """
    Декоратор для повторного выполнения асинхронной функции
    при получении серверных ошибок от Google (500, 503) или лимитов (429).
    """
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            for attempt in range(max_retries):
                try:
                    return await func(*args, **kwargs)
                except Exception as e:
                    error_msg = str(e)
                    if any(code in error_msg for code in ["500", "503", "429"]):
                        if attempt == max_retries - 1:
                            logging.error(f"❌ Все {max_retries} попытки исчерпаны. Ошибка: {error_msg}")
                            raise e 
                        
                        sleep_time = 2 ** attempt 
                        logging.warning(f"⚠️ Ошибка Google API ({error_msg}). Повторная попытка через {sleep_time} сек...")
                        await asyncio.sleep(sleep_time)
                    else:
                        raise e
        return wrapper
    return decorator
# ==========================================


# --- 1. GET: Загрузка кабинета ---


# --- Подключення до Google Таблиць ---
SCOPE = [
    "https://spreadsheets.google.com/feeds",
    "https://www.googleapis.com/auth/drive"
]

SPREADSHEET_NAME = "Pralnya"

# Раніше підключення до Google Sheets відбувалося прямо тут, на рівні імпорту модуля —
# 5 послідовних блокуючих мережевих запитів (auth + 4x worksheet()) виконувались ДО того,
# як скрипт взагалі доходив до uvicorn.run(). Якщо Google API відповідав повільніше
# звичайного — порт фізично не встигав відкритися до тайм-ауту порт-скану Render,
# і деплой падав з "no open ports detected", хоча з кодом усе було гаразд.
#
# Тепер uvicorn стартує і відкриває порт одразу, а підключення до таблиці відбувається
# вже ПІСЛЯ цього, в startup-події FastAPI — Render встигає побачити відкритий порт
# незалежно від того, наскільки швидко відповість Google.
GS_CLIENT = None
spreadsheet = None
sheet_clients = None
sheet_orders = None
sheet_atelier = None
sheet_B2B_General = None


@app.on_event("startup")
async def connect_google_sheets():
    global GS_CLIENT, spreadsheet, sheet_clients, sheet_orders, sheet_atelier, sheet_B2B_General

    creds = ServiceAccountCredentials.from_json_keyfile_name("credentials.json", SCOPE)
    GS_CLIENT = gspread.authorize(creds)
    spreadsheet = GS_CLIENT.open(SPREADSHEET_NAME)

    sheet_clients = spreadsheet.worksheet("Clients")
    sheet_orders = spreadsheet.worksheet("Лист1")
    sheet_atelier = spreadsheet.worksheet("Atelier")
    sheet_B2B_General = spreadsheet.worksheet("B2B_General")

    print("✅ Google Sheets підключено (після старту порту)")


_balance_cache = {"values": None, "expires": 0}


def get_balance_values(ttl=5):
    """Журнал «💳 Баланс» (абонемент Private). Листа ще немає (бот створює його при першій оплаті) → порожньо."""
    now = time.time()
    if _balance_cache["values"] is None or now > _balance_cache["expires"]:
        try:
            values = spreadsheet.worksheet(abonement.BALANCE_SHEET).get_all_values()
        except gspread.exceptions.WorksheetNotFound:
            values = []
        _balance_cache["values"] = values
        _balance_cache["expires"] = now + ttl
    return _balance_cache["values"]


def get_abonement_status(user_str_id: str, client_row: Optional[dict] = None) -> dict:
    """Стан абонемента Private клієнта (рівень, активність, баланс, знижка). Помилка читання → «немає абонемента»."""
    try:
        if client_row is None:
            client_row = next(
                (r for r in get_cached_records(sheet_clients, "clients") if str(r.get("telegram_id", "")) == user_str_id),
                {},
            )
        balance = abonement.balance_of(get_balance_values(), user_str_id)
        return abonement.status(client_row, balance, datetime.now().date(), PRICE_DATA)
    except Exception as e:
        print(f"⚠️ Абонемент для {user_str_id} не прочитано: {e}")
        return abonement.status({}, 0.0, datetime.now().date(), PRICE_DATA)


def abonement_view(st: dict) -> dict:
    """Стан абонемента для кабінету/асистента (JSON без дат-об'єктів)."""
    return {
        "has": bool(st["tier"]),
        "label": st["label"],
        "amount": st["amount"],
        "active": st["active"],
        "paused": st["paused"],
        "paid_until": abonement.fmt_date(st["expires"]) if st["expires"] else "",
        "balance": int(round(st["balance"])),
        "discount": st["discount"],
    }

# --- Модели данных ---
class ClientProfile(BaseModel):
    telegram_id: Any
    first_name: Optional[str] = ""
    phone: Optional[str] = ""
    apartment: Optional[str] = ""

class OrderData(BaseModel):
    user_id: Optional[Any] = None
    telegram_id: Optional[Any] = None
    username: Optional[str] = ""
    phone: Optional[str] = ""
    name: Optional[str] = ""
    address: Optional[str] = ""
    apartment: Optional[str] = ""
    items: Optional[Any] = ""
    service: Optional[str] = ""
    price: Optional[Any] = 0
    date: Optional[str] = ""
    comment: Optional[str] = ""
    pickup: Optional[str] = ""   # вікно забору (як кнопки в боті), «Принесу сам» або «Інший час»
    time_text: Optional[str] = ""  # заповнює сервер (pickup_time_text), з браузера ігнорується

class B2BData(BaseModel):
    company: str
    phone: str
    details: Optional[str] = ""
    telegram_id: Optional[Any] = None
    name: Optional[str] = ""

class AIMessageData(BaseModel):
    message: str = ""
    telegram_id: Optional[Any] = None
    name: Optional[str] = ""      # бот передає ім'я та @username клієнта для повідомлення адміну
    username: Optional[str] = ""
    
router = APIRouter()

@app.get("/api/prices")
@app.head("/api/prices")
async def get_prices(response: Response):
    """Єдиний прайс для бота й сайту (публічні дані, без персональної інформації)."""
    response.headers["Cache-Control"] = "public, max-age=300"
    return PRICE_DATA


@app.get("/api/pickup-slots")
async def get_pickup_slots(response: Response):
    """Вікна забору для Mini App — ті самі, що кнопки в боті (slots.py, київський час)."""
    response.headers["Cache-Control"] = "no-store"
    return {"slots": pickup_slots(datetime.now()), "bring_myself": BRING_MYSELF, "other": OTHER_TIME}


def normalize_phone(phone) -> str:
    """Лише цифри — так само, як бот пише телефон у Лист1 (адмінка шукає замовлення за цифрами)."""
    return "".join(ch for ch in str(phone or "") if ch.isdigit())


BRING_MYSELF_TEXT = "Принесе сам (Пн–Пт до 19:00, Сб до 17:00)"  # той самий текст, що пише бот


def pickup_time_text(order) -> str:
    """Текст для колонки «Час» (Лист1). Вікно з кнопки — першим, щоб нагадування бота його знайшло."""
    pickup = (order.pickup or "").strip()
    comment = (order.comment or "").strip()
    if pickup == OTHER_TIME:
        if not comment:
            raise HTTPException(status_code=400, detail="Напишіть у коментарі зручний день і час забору")
        return f"Інший час: {comment}"
    if pickup == BRING_MYSELF:
        base = BRING_MYSELF_TEXT
    elif pickup in pickup_slots(datetime.now()):
        base = pickup
    elif pickup:
        raise HTTPException(status_code=400, detail="Обране вікно вже недоступне, оберіть, будь ласка, інше")
    else:
        raise HTTPException(status_code=400, detail="Оберіть, будь ласка, час забору речей")
    return f"{base} · Коментар: {comment}" if comment else base


def save_phone_to_profile(order):
    """Телефон із замовлення — у профіль (лист clients), якщо там його ще немає: наступного разу підставиться сам."""
    try:
        all_clients = get_cached_records(sheet_clients, "clients")
        for i, row in enumerate(all_clients, start=2):
            if str(row.get("telegram_id", "")) == str(order.telegram_id):
                if not normalize_phone(row.get("phone", "")):
                    sheet_clients.update_cell(i, 3, order.phone)
                return
        sheet_clients.append_row([str(order.telegram_id), order.name or "", order.phone, order.address or "", "", ""])
    except Exception:
        logging.error("Не вдалося зберегти телефон у профіль", exc_info=True)


def notify_admin_handoff(tg_id, name: str, username: str, channel: str, dialog: list) -> bool:
    """Надсилає адміну розмову з AI-консультантом. Відповісти клієнту — командою /reply_<id> у боті."""
    if not ADMIN_CHAT_ID or not TELEGRAM_TOKEN or not tg_id:
        return False
    who = html.escape(name or "Клієнт")
    if username:
        who += f" (@{html.escape(str(username).lstrip('@'))})"
    lines = []
    for role, text in dialog[-8:]:
        icon = "👤" if role == "user" else "🤖"
        lines.append(f"{icon} {html.escape(text[:600])}")
    where = "бот" if channel == "bot" else "Mini App"
    msg = (
        f"🙋 <b>Клієнту потрібен адміністратор</b> (AI-консультант, {where})\n"
        f"Клієнт: {who}, id {html.escape(str(tg_id))}\n\n"
        + "\n\n".join(lines)
    )[:3800] + f"\n\nВідповісти: /reply_{int(tg_id)}"
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        resp = requests.post(url, json={"chat_id": ADMIN_CHAT_ID, "text": msg, "parse_mode": "HTML"}, timeout=10)
        if not resp.ok:
            print(f"⚠️ Передача адміну не вдалася: {resp.text[:300]}")
        return resp.ok
    except Exception as e:
        print(f"⚠️ Передача адміну не вдалася: {e}")
        return False


FINISHED_STATUS_WORDS = ("викон", "скасов", "выполн", "отмен")


def _order_sort_key(order: dict):
    """Дата замовлення для сортування: у таблиці є і «2026-12-01 10:00», і старі «08.09.2026»."""
    raw = str(order.get("date", "")).strip()
    for text, fmt in ((raw[:16], "%Y-%m-%d %H:%M"), (raw[:10], "%Y-%m-%d"),
                      (raw[:16], "%d.%m.%Y %H:%M"), (raw[:10], "%d.%m.%Y")):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return datetime.min


def _is_finished(order: dict) -> bool:
    status = str(order.get("status", "")).lower()
    return any(word in status for word in FINISHED_STATUS_WORDS)


def orders_for_assistant(tg_id) -> dict:
    """
    Відповідь інструмента get_my_orders: лише замовлення клієнта з цим telegram_id.
    Активні (до 5 найновіших) + одне останнє завершене; решта завершених — лише кількістю,
    щоб асистент не перелічував клієнту всю історію.
    """
    if sheet_orders is None or sheet_clients is None or sheet_atelier is None:
        return {"error": "таблиця замовлень зараз недоступна"}
    data = collect_client_data(str(tg_id))
    all_orders = sorted(data["orders"], key=_order_sort_key)

    def view(o):
        return {
            "номер": o["id"],
            "тип": "ательє" if o["type"] == "atelier" else "пральня",
            "дата": o["date"],
            "статус": str(o["status"]),
            "речі": o["items"][:200],
            "сума": o["price"],
        }

    active = [o for o in all_orders if not _is_finished(o)][-5:]
    finished = [o for o in all_orders if _is_finished(o)]
    result = {
        "активні_замовлення": [view(o) for o in reversed(active)],
        "останнє_завершене": view(finished[-1]) if finished else None,
        "ще_завершених_раніше": max(len(finished) - 1, 0),
        "знижка_pralnya_club_відсотків": data["client"]["club_discount"],
        "знижка_до_нових_замовлень_відсотків": data["client"]["discount"],
        "абонемент_private": {
            "є": data["client"]["abonement"]["has"],
            "рівень": data["client"]["abonement"]["label"],
            "активний": data["client"]["abonement"]["active"],
            "сплачено_до": data["client"]["abonement"]["paid_until"],
            "баланс_грн": data["client"]["abonement"]["balance"],
        },
        "сума_замовлень_грн": int(round(data["total_spent"])),
    }
    if not all_orders:
        result["примітка"] = "У цього клієнта ще немає замовлень."
    elif not active:
        result["примітка"] = "Активних замовлень немає."
    return result


def make_orders_runner(tg_id):
    """Інструменти асистента для конкретного клієнта (id з підпису Telegram або від бота)."""
    async def runner(name: str, args: dict) -> dict:
        if name != brain.ORDERS_TOOL_NAME:
            return {"error": "невідомий інструмент"}
        return await asyncio.to_thread(orders_for_assistant, tg_id)
    return runner


# --- Журнал запитань до AI-асистента (лист «AI_log») ---
# Лист створює адміністратор вручну (заголовки: Дата | Канал | Telegram ID | Ім'я | Питання | Відповідь | Кнопки | Передано адміну).
# Немає листа — журнал просто не пишеться; перевіряємо його появу раз на 10 хв.
AI_LOG_SHEET = "AI_log"
_ai_log = {"sheet": None, "checked": 0.0}


def write_ai_log(channel: str, tg_id, name: str, question: str, answer: str, actions: list, handoff: str):
    try:
        if _ai_log["sheet"] is None:
            if spreadsheet is None or time.time() - _ai_log["checked"] < 600:
                return
            _ai_log["checked"] = time.time()
            try:
                _ai_log["sheet"] = spreadsheet.worksheet(AI_LOG_SHEET)
            except gspread.exceptions.WorksheetNotFound:
                return
        _ai_log["sheet"].append_row([
            datetime.now().strftime("%Y-%m-%d %H:%M"),
            "бот" if channel == "bot" else "Mini App",
            str(tg_id or ""),
            name or "",
            question[:1000],
            answer[:2000],
            ", ".join(actions),
            handoff,
        ], value_input_option="RAW")
    except Exception as e:
        print(f"⚠️ AI_log не записано: {e}")


# --- Перевірені відповіді адміністратора (лист «AI_FAQ», його створює бот при першому додаванні) ---
AI_FAQ_SHEET = "AI_FAQ"
AI_FAQ_TTL = 600
_ai_faq = {"items": [], "loaded": 0.0}


def load_ai_faq() -> list:
    """[(питання, відповідь), ...] з активних рядків, найновіші першими; кеш 10 хв. Немає листа — порожньо."""
    if spreadsheet is None or time.time() - _ai_faq["loaded"] < AI_FAQ_TTL:
        return _ai_faq["items"]
    _ai_faq["loaded"] = time.time()
    try:
        rows = spreadsheet.worksheet(AI_FAQ_SHEET).get_all_values()
    except gspread.exceptions.WorksheetNotFound:
        _ai_faq["items"] = []
        return []
    except Exception as e:
        print(f"⚠️ AI_FAQ не прочитано: {e}")
        return _ai_faq["items"]
    items = []
    for row in rows[1:]:
        row = (row + [""] * 5)[:5]
        question, answer, active = row[1].strip(), row[2].strip(), row[4].strip().lower()
        if question and answer and active not in ("ні", "нет", "no", "0"):
            items.append((question, answer))
    _ai_faq["items"] = list(reversed(items))
    return _ai_faq["items"]


async def run_assistant(message: str, tg_id, name: str, username: str, channel: str) -> dict:
    """Відповідь асистента + передача адміністратору, якщо модель про це попросила, + запис у журнал."""
    runner = None
    try:
        int(tg_id)
        runner = make_orders_runner(tg_id)
    except (TypeError, ValueError):
        pass
    faq = await asyncio.to_thread(load_ai_faq)
    reply = await brain.answer(message, str(tg_id or "unknown"), channel, PRICE_DATA, tool_runner=runner, faq=faq)
    text, handoff = reply.text, ""
    if reply.handoff:
        person = str(tg_id or "unknown")
        if runner is None:
            text, handoff = f"{reply.text}\n\n{brain.HANDOFF_FAILED}", "ні (немає id)"
        elif not brain.handoff_due(person):
            text, handoff = f"{reply.text}\n\n{brain.HANDOFF_ALREADY}", "вже передано"
        elif await asyncio.to_thread(notify_admin_handoff, tg_id, name, username, channel, reply.dialog):
            text, handoff = f"{reply.text}\n\n{brain.HANDOFF_SENT}", "так"
        else:
            brain.handoff_failed(person)
            text, handoff = f"{reply.text}\n\n{brain.HANDOFF_FAILED}", "не вдалося"
    # у журналі позначаємо заглушки, щоб збій не плутати з відповіддю асистента
    log_text = text
    if reply.text in (brain.FALLBACK_ERROR, brain.FALLBACK_NO_KEY, brain.FALLBACK_LIMIT):
        log_text = "[ЗБІЙ, заглушка] " + text
    # журнал пишемо у фоні, щоб клієнт не чекав Google Sheets
    asyncio.get_running_loop().run_in_executor(
        None, write_ai_log, channel, tg_id, name, (message or "")[:1000], log_text, reply.actions, handoff)
    return {"reply": text, "actions": reply.actions}


@app.post("/api/ai")
async def ai_chat(data: AIMessageData, tg_user: dict = Depends(require_tg_user)):
    """Асистент у Mini App. Клієнта визначаємо з підпису Telegram, а не з telegram_id у тілі запиту."""
    name = " ".join(x for x in (tg_user.get("first_name"), tg_user.get("last_name")) if x)
    result = await run_assistant(data.message, tg_user.get("id"), name, tg_user.get("username") or "", "miniapp")
    return {"status": "success", **result}


@app.post("/api/ai/bot")
async def ai_chat_bot(data: AIMessageData, x_bot_signature: Optional[str] = Header(default=None)):
    """Асистент для Telegram-бота (бот пересилає сюди вільні запитання клієнтів)."""
    expected = bot_ai_signature()
    if not expected or not hmac.compare_digest(expected, x_bot_signature or ""):
        raise HTTPException(status_code=401, detail="unauthorized")
    result = await run_assistant(data.message, data.telegram_id, data.name or "", data.username or "", "bot")
    return {"status": "success", **result}

# --- 1. GET: Загрузка кабинета ---
def get_loyalty_discount(total_spent: float) -> int:
    """
    Знижка постійного клієнта Pralnya Club за сумою витрачених коштів
    (навмисно НЕ за кількістю замовлень — інакше знижку можна "накрутити",
    замовляючи по одній футболці багато разів).
    Максимум — 10%. Пороги (в ₴) легко змінити тут, в одному місці.
    """
    if total_spent >= 5000:
        return 10
    if total_spent >= 2000:
        return 5
    return 0


def collect_client_data(user_str_id: str) -> dict:
    """Дані клієнта, його замовлення (пральня + ательє) і знижка Pralnya Club. Спільне для кабінету та AI-асистента."""
    client_data = {"name": "", "phone": "", "apartment": "", "discount": 0}
    client_row = {}

    # 1. Шукаємо дані клієнта (через кеш)
    all_clients = get_cached_records(sheet_clients, "clients")
    for row in all_clients:
        if str(row.get("telegram_id", "")) == user_str_id:
            client_row = row
            client_data = {
                "name": row.get("name", ""),
                "phone": str(row.get("phone", "")),
                "apartment": str(row.get("apartment", "")),
                "discount": 0
            }
            break

    client_orders = []
    total_spent = 0.0

    # 2. Збираємо замовлення ПРАЛЬНІ (через кеш)
    all_orders = get_cached_records(sheet_orders, "orders")
    for row in all_orders:
        order_tg_id = str(row.get("telegram_id", ""))
        order_phone = str(row.get("Телефон", ""))

        if order_tg_id == user_str_id or same_phone(client_data["phone"], order_phone):
            if "Скасовано" not in str(row.get("Статус", "")) and not str(row.get("Скасування", "")).strip():
                total_spent += parse_price_value(row.get("Сума", ""))
            client_orders.append({
                "id": str(row.get("Номер замовлення", "")),
                "status": row.get("Статус", ORDER_INITIAL_STATUS),
                "items": str(row.get("Речі", "")),
                "date": str(row.get("Дата", "")),
                "price": format_price(row.get("Сума", "")),
                "type": "laundry"
            })

    # 3. Збираємо заявки АТЕЛЬЄ (через кеш)
    # Примітка: суму ательє свідомо НЕ додаємо до total_spent — вона орієнтовна
    # до огляду майстром, тому клієнту показуємо "Після огляду", а не число.
    all_atelier = get_cached_records(sheet_atelier, "atelier")
    for row in all_atelier:
        order_tg_id = str(row.get("Telegram ID", ""))

        if order_tg_id == user_str_id:
            client_orders.append({
                "id": str(row.get("Номер заявки", "")),
                "status": row.get("Статус", ATELIER_INITIAL_STATUS),
                "items": str(row.get("Опис", "")),
                "date": str(row.get("Дата", "")),
                "price": "Після огляду",
                "type": "atelier"
            })

    # 4. Знижка Pralnya Club — рахуємо від реальної суми витрат (пральня, без ательє)
    client_data["discount"] = get_loyalty_discount(total_spent)

    # 5. Абонемент Private: показуємо окремо; знижка до нових замовлень — більша з двох
    abon = get_abonement_status(user_str_id, client_row)
    client_data["club_discount"] = client_data["discount"]
    client_data["discount"], client_data["discount_source"] = abonement.best_discount(client_data["discount"], abon)
    client_data["abonement"] = abonement_view(abon)
    return {"client": client_data, "orders": client_orders, "total_spent": total_spent}


@app.get("/api/cabinet")
@retry_google_api(max_retries=3)
async def get_cabinet(user_id: Optional[int] = None, tg_user: dict = Depends(require_tg_user)):
    try:
        # user_id з адреси більше не використовується: клієнта визначає підпис Telegram
        data = collect_client_data(str(tg_user["id"]))
        return {"client": data["client"], "orders": data["orders"]}

    except Exception as e:
        print(f"❌ Ошибка при получении данных: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# --- 2. POST: Сохранение профиля ---
@app.post("/api/cabinet")
async def update_cabinet(profile: ClientProfile, tg_user: dict = Depends(require_tg_user)):
    try:
        profile.telegram_id = tg_user["id"]
        user_str_id = str(profile.telegram_id)
        all_clients = sheet_clients.get_all_records(numericise_ignore=["all"])
        
        row_index = None
        for i, row in enumerate(all_clients, start=2):  
            if str(row.get("telegram_id", "")) == user_str_id:
                row_index = i
                break

        if row_index:
            # Порожні поля не затирають уже збережені дані
            if profile.first_name:
                sheet_clients.update_cell(row_index, 2, profile.first_name)
            if profile.phone:
                sheet_clients.update_cell(row_index, 3, profile.phone)
            if profile.apartment:
                sheet_clients.update_cell(row_index, 4, profile.apartment)
        else:
            new_row = [profile.telegram_id, profile.first_name, profile.phone, profile.apartment, "", ""]
            sheet_clients.append_row(new_row)
        return {"status": "success"}
    except Exception as e:
        print(f"❌ Ошибка при сохранении профиля: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# --- Єдині статуси (ті самі, що в боті PralnyaVdoma.py) ---
ORDER_INITIAL_STATUS = "Очікує"        # Лист1: Очікує → 🧺 В роботі → 🚚 Доставляється → ✅ Виконано / ❌ Скасовано
ATELIER_INITIAL_STATUS = "Нова"        # Atelier: Нова → В роботі → Готово / Скасовано
B2B_INITIAL_STATUS = "Нова заявка"     # B2B_General: Нова заявка → В процесі переговорів → Погоджено / Відхилено


def make_number(prefix, now=None):
    """Номер заявки: префікс + час + 3 випадкові символи (два замовлення в одну секунду не збігаються)."""
    now = now or datetime.now()
    return f"{prefix}-{int(now.timestamp())}{uuid.uuid4().hex[:3].upper()}"


def esc(value):
    """Екранування для повідомлень Telegram з parse_mode=HTML: символ < в імені чи коментарі не зламає відправку."""
    return html.escape(str(value or ""), quote=False)


# Захист від подвійного натискання «Оформити»: однаковий кошик від того самого клієнта за 60 с
_recent_orders = {}
DUPLICATE_WINDOW = 60


def is_duplicate_request(telegram_id, priced_items):
    key = (str(telegram_id), tuple(sorted((i["id"], i["quantity"]) for i in priced_items)))
    now = time.time()
    for k, ts in list(_recent_orders.items()):
        if now - ts > DUPLICATE_WINDOW:
            _recent_orders.pop(k, None)
    if key in _recent_orders:
        return True
    _recent_orders[key] = now
    return False


def invalidate_cache(*keys):
    """Після запису в таблицю скидаємо кеш, щоб кабінет одразу показав нове замовлення."""
    for k in keys:
        if k in cache_storage:
            cache_storage[k]["data"] = None


def same_phone(a, b) -> bool:
    """Той самий номер у різних записах (0931112233 = +380931112233): останні 10 цифр, як у боті (order_belongs_to)."""
    da, db = normalize_phone(a), normalize_phone(b)
    return bool(da) and bool(db) and da[-10:] == db[-10:]


def apply_discount(amount, percent):
    """Сума зі знижкою — одне округлення для замовлення і для попереднього розрахунку в Mini App."""
    return round(amount * (1 - percent / 100)) if percent else amount


def laundry_discount(telegram_id, phone=""):
    """
    Знижка до нового замовлення пральні: (відсоток, назва, стан абонемента).
    Pralnya Club рахується від суми попередніх нескасованих замовлень за Telegram ID АБО телефоном —
    так само, як у кабінеті (collect_client_data) і в боті (get_client_total_spent).
    Ательє в Лист1 не потрапляє, тому в накопичення не входить.
    """
    tg = str(telegram_id or "")
    rows = get_cached_records(sheet_orders, "orders_loyalty", ttl=LOYALTY_CACHE_TTL)
    prev_total_spent = sum(
        parse_price_value(row.get("Сума", ""))
        for row in rows
        if (str(row.get("telegram_id", "")) == tg
            or same_phone(phone, row.get("Телефон", "")))
        and "Скасовано" not in str(row.get("Статус", ""))
        and not str(row.get("Скасування", "")).strip()
    )
    club_discount = get_loyalty_discount(prev_total_spent)
    # Абонемент Private: більша зі знижок (Club або рівень абонемента), не сумуються
    abon = get_abonement_status(tg)
    percent, source = abonement.best_discount(club_discount, abon)
    return percent, source, abon


class QuoteData(BaseModel):
    items: Optional[Any] = None
    phone: Optional[str] = ""


@app.post("/api/quote")
async def quote_order(data: QuoteData, tg_user: dict = Depends(require_tg_user)):
    """
    Попередній розрахунок кошика для екрана оформлення: ті самі ціни, знижка й округлення,
    що й при створенні замовлення. Нічого не записує.
    """
    priced_items, _ = price_cart(data.items)
    laundry = sum(i["price"] * i["quantity"] for i in priced_items if i["section"] != "atelier")
    atelier = sum(i["price"] * i["quantity"] for i in priced_items if i["section"] == "atelier")
    percent, source = 0, ""
    if laundry:
        try:
            percent, source, _ = laundry_discount(tg_user["id"], data.phone)
        except Exception:
            print(f"⚠️ /api/quote: знижку не пораховано\n{traceback.format_exc()}")
    laundry_total = apply_discount(laundry, percent)
    return {
        "laundry_subtotal": int(laundry),
        "discount_percent": percent,
        "discount_source": source,
        "laundry_total": int(laundry_total),
        "atelier_total": int(atelier),
        "total": int(laundry_total + atelier),
    }


# --- 3. POST: Создание заказа (Прачечная / Ателье) ---
@app.post("/api/orders")  # Check your endpoint name (/api/order or /api/orders)
@app.post("/api/order")
@app.post("/api/order/")
async def create_order(order: OrderData, tg_user: dict = Depends(require_tg_user)):
    try:
        # Клієнт — лише той, чий підпис Telegram перевірено; telegram_id з тіла запиту ігнорується
        order.telegram_id = tg_user["id"]
        order.username = f"@{tg_user['username']}" if tg_user.get("username") else ""
        # Телефон обов'язковий: за ним адмін знаходить замовлення («Змінити статус») і зв'язується з клієнтом
        order.phone = normalize_phone(order.phone)
        if len(order.phone) < 10:
            raise HTTPException(status_code=400, detail="Вкажіть, будь ласка, номер телефону для зв'язку")
        if not (order.address or order.apartment or "").strip():
            raise HTTPException(status_code=400, detail="Вкажіть, будь ласка, квартиру")
        order.address = (order.address or order.apartment).strip()
        order.time_text = pickup_time_text(order)
        # Ціни — лише з серверного каталогу (catalog/prices.json), суми з браузера ігноруються
        priced_items, catalog_total = price_cart(order.items)
        if is_duplicate_request(order.telegram_id, priced_items):
            raise HTTPException(status_code=409, detail="Це замовлення вже прийнято")

        # Змішаний кошик ділимо: послуги ательє — у лист Atelier, решта — у Лист1 (пральня).
        # Раніше весь кошик з хоча б однією послугою ательє йшов в Atelier, і прання губилось.
        atelier_items = [i for i in priced_items if i["section"] == "atelier"]
        laundry_items = [i for i in priced_items if i["section"] != "atelier"]
        order_ids = []
        if atelier_items:
            order_ids.append(await _create_atelier_order(order, atelier_items))
        if laundry_items:
            order_ids.append(await _create_laundry_order(order, laundry_items))
        save_phone_to_profile(order)
        invalidate_cache("orders", "orders_loyalty", "atelier", "clients")
        return {"status": "success", "order_id": ", ".join(order_ids), "order_ids": order_ids}

    except HTTPException:
        raise
    except Exception as e:
        print("❌ Ошибка при создании заказа:")
        print(traceback.format_exc())
        raise HTTPException(status_code=500, detail=str(e))


async def _create_atelier_order(order, priced_items):
        now = datetime.now()
        date_str = now.strftime("%Y-%m-%d %H:%M")
        if True:
            order_id = make_number("ATL", now)
            item_names = []
            
            # 1. Создаем переменную для подсчета общей суммы
            total_price = 0 
            
            for item in priced_items:
                total_price += item["price"] * item["quantity"]
                if item["quantity"] > 1:
                    item_names.append(f"• {item['name']} — {item['quantity']} шт.")
                else:
                    item_names.append(f"• {item['name']}")
                                
            if not item_names:
                item_names.append("• Послуги ательє (деталі не розпізнано)")

            items_text = "\n".join(item_names)
            
            # 4. Форматируем сумму, чтобы было красиво (отсекаем нули)
            formatted_price = f"{int(total_price)} ₴"

            # 5. Собираем строку для таблицы
           # 5. Собираем строку для таблицы (с твоим новым порядком колонок)
            new_row = [
                date_str,                 # 1-я: Дата
                order.name,               # 2-я: Имя
                str(order.telegram_id),   # 3-я: Telegram ID
                order.username or "",     # 4-я: Username
                items_text,               # 5-я: Послуги (Названия)
                "",                       # 6-я: Фото
                ATELIER_INITIAL_STATUS,   # 7-я: Статус
                f"Тел.: {order.phone} · Забір: {order.time_text}",  # 8-я (H): Коментар — телефон і час забору
                ATELIER_INITIAL_STATUS,   # 9-я: Останній повідомлений статус (клієнт уже отримав підтвердження)
                order_id,                 # 10-я: Номер заявки
                formatted_price           # 11-я: СУМА
            ]

            sheet_atelier.append_row(new_row)
            print(f"✅ Заявка в Ательє {order_id} успішно записана! Сума: {formatted_price}")

            # === НОВИЙ БЛОК: УВЕДОМЛЕНИЯ В TELEGRAM (АТЕЛЬЕ) ===
            
            # 1. Сообщение для клиента
            client_text = (
                f"✅ <b>Заявку успішно відправлено!</b>\n\n"
                f"<b>Номер:</b> {order_id}\n"
                f"<b>Послуги:</b>\n{items_text}\n"
                f"<b>Орієнтовна сума:</b> {formatted_price}\n"
                f"<b>Час забору:</b> {esc(order.time_text)}\n\n"
                f"Майстер зв'яжеться з вами найближчим часом! ✂️"
            )
            # Отправляем клиенту по его telegram_id
            send_tg_message(order.telegram_id, client_text)
            
            # 2. Сообщение для администратора (Тебе и Светлане Николаевне)
            admin_text = (
                f"✂️ <b>НОВА ЗАЯВКА (Ательє)</b> ✂️\n\n"
                f"<b>Номер:</b> {order_id}\n"
                f"<b>Клієнт:</b> {esc(order.name)}\n"
                f"<b>Телефон:</b> {esc(order.phone)}\n"
                f"<b>Адреса:</b> {esc(order.address)}\n"
                f"<b>Забір:</b> {esc(order.time_text)}\n"
                f"<b>Послуги:</b>\n{items_text}\n"
                f"<b>Орієнтовна сума:</b> {formatted_price}"
            )
            # Отправляем в админский чат
            send_tg_message(ADMIN_CHAT_ID, admin_text)
            
            # ====================================================

            return order_id


async def _create_laundry_order(order, priced_items):
        now = datetime.now()
        catalog_total = sum(i["price"] * i["quantity"] for i in priced_items)
        if True:
            # 1. Красиво форматируем вещи с учетом количества
            item_names = [
                f"{item['name']} ({item['quantity']} шт)" if item["quantity"] > 1 else item["name"]
                for item in priced_items
            ]
            items_str = ", ".join(item_names)

            # 1.5 Знижка: Pralnya Club або абонемент Private (та сама функція, що й /api/quote)
            loyalty_discount, discount_source, abon = laundry_discount(order.telegram_id, order.phone)
            price_before_discount = catalog_total
            total_price = apply_discount(catalog_total, loyalty_discount)

            # 2. Генерируем ID для прачечной
            order_id = make_number("ORD", now)
            
            # 3. Собираем массив строк для Прачечной
            new_row = [
                now.strftime("%Y-%m-%d"),
                order.name,
                order.phone,
                order.address,
                items_str,
                order.time_text,          # F Час — вікно забору (+ коментар), як у боті; з нього бот шле нагадування
                "",
                abon["label"] if abon["active"] else "",  # H Підписка — рівень абонемента Private
                ORDER_INITIAL_STATUS,     # I Статус (як у боті)
                "",
                total_price,
                "",
                order_id,
                ORDER_INITIAL_STATUS,     # N Останній повідомлений статус — клієнт уже отримав підтвердження
                "",
                str(order.telegram_id)
            ]
            
            sheet_orders.append_row(new_row)
            print(f"✅ Заказ {order_id} ({items_str}) успішно записано! Знижка: {loyalty_discount}%")
            
            # === НОВИЙ БЛОК: УВЕДОМЛЕНИЯ В TELEGRAM (ПРАЧЕЧНАЯ) ===
            
            discount_line = f"<b>Знижка ({discount_source}):</b> -{loyalty_discount}% (було {int(price_before_discount)} ₴)\n" if loyalty_discount > 0 else ""

            # 1. Сообщение для клиента
            client_text = (
                f"🫧 <b>Ваше замовлення прийнято!</b>\n\n"
                f"<b>Номер:</b> {order_id}\n"
                f"<b>Речі:</b> {items_str}\n"
                f"{discount_line}"
                f"<b>Сума:</b> {int(total_price)} ₴\n"
                f"<b>Час забору:</b> {esc(order.time_text)}\n\n"
                f"Дякуємо, що обрали PralnyaVdoma! 💙"
            )
            send_tg_message(order.telegram_id, client_text)
            
            # 2. Сообщение для адміністратора 
            admin_text = (
                f"🫧 <b>НОВЕ ЗАМОВЛЕННЯ (Пральня)</b> 🫧\n\n"
                f"<b>Номер:</b> {order_id}\n"
                f"<b>Клієнт:</b> {esc(order.name)}\n"
                f"<b>Телефон:</b> {esc(order.phone)}\n"
                f"<b>Квартира:</b> {esc(order.address)}\n"
                f"<b>Речі:</b> {items_str}\n"
                f"{discount_line}"
                f"<b>Сума:</b> {int(total_price)} ₴\n"
                f"<b>Забір:</b> {esc(order.time_text)}"
            )
            send_tg_message(ADMIN_CHAT_ID, admin_text, reply_markup=quick_status_markup(order_id))
            
            # ====================================================

            return order_id

# Кэш в памяти для Google Таблиц (время жизни — 60 секунд по умолчанию)
cache_storage = {
    "clients": {"data": None, "expires": 0},
    "orders": {"data": None, "expires": 0},
    "orders_loyalty": {"data": None, "expires": 0},  # окремий, короткий TTL — від нього залежить сума до сплати
    "atelier": {"data": None, "expires": 0}
}
CACHE_TTL = 60
LOYALTY_CACHE_TTL = 5  # секунд — набагато коротший за звичайний, щоб два швидких замовлення поспіль рахували коректно

def get_cached_records(sheet, cache_key, ttl=None):
    global cache_storage
    now = time.time()
    effective_ttl = CACHE_TTL if ttl is None else ttl
    # Если кэш пустой или устарел — делаем реальный запрос к Google Таблице
    if cache_storage[cache_key]["data"] is None or now > cache_storage[cache_key]["expires"]:
        # numericise_ignore=["all"]: gspread інакше перетворює "720,00" на 72000
        # (через це раніше був костиль «ділити суми ≥10000 на 100»)
        cache_storage[cache_key]["data"] = sheet.get_all_records(numericise_ignore=["all"])
        cache_storage[cache_key]["expires"] = now + effective_ttl
    return cache_storage[cache_key]["data"]

    
# --- 4. POST: Заявка B2B (Співпраця) ---
@app.post("/api/b2b")
async def create_b2b_request(data: B2BData, tg_user: dict = Depends(require_tg_user)):
    try:
        data.telegram_id = tg_user["id"]
        username = f"@{tg_user['username']}" if tg_user.get("username") else ""
        now = datetime.now()
        date_str = now.strftime("%Y-%m-%d %H:%M")
        
        # Генерируем простой номер заявки (например: B2B-26081540 — дата и время)
        order_number = make_number("B2B", now)

        # Формируем строку из 12 элементов строго под новую единую структуру
        new_row = [
            date_str,                           # 1. Дата
            "Mini App",                         # 2. Джерело
            order_number,                       # 3. Номер заявки
            data.company,                       # 4. Клієнт (Ім'я / Компанія)
            data.phone,                         # 5. Телефон
            data.details or "",                 # 6. Опис / Деталі
            "",                                 # 7. Фото (в B2B форме Mini App его нет)
            str(data.telegram_id or ""),        # 8. Telegram ID
            username,                           # 9. Username (если передается в B2BData)
            B2B_INITIAL_STATUS,                 # 10. Статус
            "",                                 # 11. Коментар адміна (пусто)
            B2B_INITIAL_STATUS                  # 12. Останній повідомлений статус — клієнт уже отримав підтвердження
        ]

        # Записываем на наш единый лист (убедитесь, что sheet_b2b указывает на B2B_General)
        sheet_B2B_General.append_row(new_row)
        print(f"✅ B2B заявка №{order_number} від {data.company} успішно збережена!")
        invalidate_cache("clients")

        # 1. Повідомлення клієнту в Телеграм
        client_text = (
            f"🤝 <b>Дякуємо за запит на співпрацю!</b>\n"
            f"<b>Номер заявки:</b> #{order_number}\n\n"
            f"<b>Компанія:</b> {esc(data.company)}\n"
            f"Наш менеджер зв'яжеться з вами найближчим часом для обговорення індивідуальних умов."
        )
        if data.telegram_id:
            send_tg_message(data.telegram_id, client_text)

        # 2. Повідомлення адміністратору (в адмінський чат)
        admin_text = (
            f"💼 <b>НОВА B2B ЗАЯВКА (Mini App) №{order_number}</b> 💼\n\n"
            f"<b>Компанія:</b> {esc(data.company)}\n"
            f"<b>Телефон:</b> {esc(data.phone)}\n"
            f"<b>Деталі:</b> {esc(data.details) or 'Не вказано'}\n"
            f"<b>Telegram ID:</b> {data.telegram_id or 'Невідомо'}"
        )
        send_tg_message(ADMIN_CHAT_ID, admin_text)

        return {"status": "success", "order_number": order_number}

    except Exception as e:
        print(f"❌ Помилка створення B2B заявки: {e}")
        raise HTTPException(status_code=500, detail=str(e))

def parse_price_value(val) -> float:
    """
    Сума з таблиці в будь-якому вигляді: 1200, "720,00", "1 910,00", "450 ₴", "1.910,50" -> float.
    Некоректне/порожнє значення -> 0. Використовується для витрат клієнта (Pralnya Club).
    """
    text = str(val or "").replace("\xa0", "").replace(" ", "")
    text = re.sub(r"[^0-9,.\-]", "", text).replace(",", ".")
    if text.count(".") > 1:
        head, _, tail = text.rpartition(".")
        text = head.replace(".", "") + "." + tail
    try:
        return float(text) if text else 0.0
    except ValueError:
        return 0.0


def format_price(val):
    """Сума для показу клієнту: «1910 грн»."""
    if val in (None, ""):
        return "0 грн"
    num = parse_price_value(val)
    if num == 0 and not re.search(r"\d", str(val)):
        return str(val)
    return f"{int(round(num))} грн"



# ---------- Перегляд фото замовлення за посиланням (2026-12-07) ----------
# Бот зберігає фото як file_id Telegram (колонки «Фото», «Фото приймання», «Фото клієнта» у Лист1)
# і пише в колонку «Фото (перегляд)» посилання /photos/<номер>?s=<підпис>. Сторінка показує всі фото
# замовлення; самі картинки віддає /photo-file/<file_id>?s=<підпис>, підтягуючи їх з Telegram тут,
# на сервері, тож токен бота у посилання не потрапляє. Підпис — HMAC від TELEGRAM_TOKEN, як bot_ai_signature().
PHOTO_COLUMNS = [("Фото", "Фото під час оформлення"), ("Фото приймання", "Фото при прийманні"), ("Фото клієнта", "Фото від клієнта")]
_photo_file_cache = {}  # file_id -> (bytes, content_type); невеликий кеш, щоб не тягнути з Telegram щоразу
PHOTO_CACHE_MAX = 60


def photo_signature(value: str) -> str:
    if not TELEGRAM_TOKEN:
        return ""
    return hmac.new(TELEGRAM_TOKEN.encode(), ("pralnya-photo:" + value).encode(), hashlib.sha256).hexdigest()[:24]


def _photo_sig_ok(value: str, sig: str) -> bool:
    expected = photo_signature(value)
    return bool(expected) and hmac.compare_digest(expected, sig or "")


@app.get("/photos/{order_number}")
def order_photos_page(order_number: str, s: str = ""):
    if not _photo_sig_ok(order_number, s):
        raise HTTPException(status_code=404, detail="Not found")
    if sheet_orders is None:
        raise HTTPException(status_code=503, detail="Таблиця ще підключається, оновіть сторінку за хвилину")
    values = sheet_orders.get_all_values()
    headers = values[0] if values else []
    row = None
    if "Номер замовлення" in headers:
        col = headers.index("Номер замовлення")
        row = next((r for r in values[1:] if len(r) > col and r[col].strip() == order_number), None)
    if row is None:
        raise HTTPException(status_code=404, detail="Замовлення не знайдено")

    sections = []
    for column, title in PHOTO_COLUMNS:
        if column not in headers:
            continue
        idx = headers.index(column)
        ids = (row[idx] if len(row) > idx else "").split()
        if not ids:
            continue
        imgs = "".join(
            f'<a href="/photo-file/{fid}?s={photo_signature(fid)}" target="_blank">'
            f'<img loading="lazy" src="/photo-file/{fid}?s={photo_signature(fid)}" alt=""></a>'
            for fid in ids
        )
        sections.append(f"<h2>{esc(title)} · {len(ids)}</h2><div class='grid'>{imgs}</div>")
    body = "".join(sections) or "<p>Фото до цього замовлення ще немає.</p>"
    page = (
        "<!DOCTYPE html><html lang='uk'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'><meta name='robots' content='noindex,nofollow'>"
        f"<title>Фото {esc(order_number)}</title><style>"
        "body{margin:0;padding:24px;font-family:system-ui,-apple-system,Segoe UI,sans-serif;background:#f6f3ee;color:#2b2622}"
        "h1{font-size:20px;margin:0 0 4px}h2{font-size:15px;margin:28px 0 10px;color:#6b625a;font-weight:600}"
        ".grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:10px}"
        ".grid img{width:100%;aspect-ratio:1;object-fit:cover;border-radius:12px;background:#e8e2d9;display:block}"
        "p{color:#6b625a}</style></head><body>"
        f"<h1>Пральня Вдома · замовлення {esc(order_number)}</h1>"
        "<p>Натисніть на фото, щоб відкрити в повному розмірі.</p>"
        f"{body}</body></html>"
    )
    return Response(content=page, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})


@app.get("/photo-file/{file_id}")
def order_photo_file(file_id: str, s: str = ""):
    if not _photo_sig_ok(file_id, s):
        raise HTTPException(status_code=404, detail="Not found")
    cached = _photo_file_cache.get(file_id)
    if not cached:
        try:
            info = requests.get(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getFile", params={"file_id": file_id}, timeout=10
            ).json()
            path = info["result"]["file_path"]
            resp = requests.get(f"https://api.telegram.org/file/bot{TELEGRAM_TOKEN}/{path}", timeout=20)
            resp.raise_for_status()
        except Exception:
            # Не логуємо URL: у ньому токен бота
            logging.warning("Фото %s… не отримано з Telegram", file_id[:12])
            raise HTTPException(status_code=502, detail="Не вдалося отримати фото")
        content_type = "image/png" if path.lower().endswith(".png") else "image/jpeg"
        cached = (resp.content, content_type)
        if len(_photo_file_cache) >= PHOTO_CACHE_MAX:
            _photo_file_cache.pop(next(iter(_photo_file_cache)))
        _photo_file_cache[file_id] = cached
    return Response(content=cached[0], media_type=cached[1], headers={"Cache-Control": "private, max-age=86400"})



# ---------- Фото від клієнта з Mini App (2026-12-07) ----------
# Клієнт додає фото при оформленні або в кабінеті. Mini App стискає фото (до 1600 px, JPEG) і шле base64.
# API надсилає їх адміну в Telegram (так отримуємо file_id, як у бота) і дописує file_id у колонку
# «Фото клієнта» (Лист1 для пральні, Atelier для ATL-…), а в Лист1 — ще й посилання «Фото (перегляд)».
PHOTO_UPLOAD_MAX = 10
PHOTO_UPLOAD_MAX_CHARS = 4_000_000  # ~3 МБ на одне фото після base64
PHOTO_LINK_COL = "Фото (перегляд)"
PHOTO_VIEW_BASE = os.getenv("PHOTO_VIEW_BASE", "https://mini-mrip.onrender.com").rstrip("/")


class OrderPhotoData(BaseModel):
    order_id: str
    images: list[str]


def _find_order_for_photos(order_number: str):
    """(sheet, headers, номер рядка, рядок, індекс колонки Telegram ID) або None."""
    if order_number.startswith("ATL-"):
        ws, number_idx, tg_idx = sheet_atelier, 9, 2
    else:
        ws, number_idx, tg_idx = sheet_orders, None, 15
    if ws is None:
        raise HTTPException(status_code=503, detail="Сервер ще запускається, спробуйте за хвилину")
    values = ws.get_all_values()
    if not values:
        return None
    headers = values[0]
    if number_idx is None:
        number_idx = headers.index("Номер замовлення")
    for row_number, row in enumerate(values[1:], start=2):
        if len(row) > number_idx and row[number_idx].strip() == order_number:
            return ws, headers, row_number, row, tg_idx
    return None


def _column_index(ws, headers, name):
    if name in headers:
        return headers.index(name)
    ws.update_cell(1, len(headers) + 1, name)
    headers.append(name)
    return len(headers) - 1


def _send_photo_to_admin(image_bytes: bytes, caption: str = "") -> str:
    resp = requests.post(
        f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendPhoto",
        data={"chat_id": ADMIN_CHAT_ID, "caption": caption, "parse_mode": "HTML"},
        files={"photo": ("photo.jpg", image_bytes, "image/jpeg")},
        timeout=30,
    )
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description") or "sendPhoto failed")
    return data["result"]["photo"][-1]["file_id"]


@app.post("/api/order-photo")
def upload_order_photo(data: OrderPhotoData, background: BackgroundTasks, tg_user: dict = Depends(require_tg_user)):
    """Перевіряє замовлення й одразу відповідає; надсилання в Telegram і запис у таблицю — у фоні,
    щоб клієнт не чекав, поки фото по черзі підуть адміну."""
    order_number = (data.order_id or "").strip()
    images = [img for img in (data.images or []) if img][:PHOTO_UPLOAD_MAX]
    if not order_number or not images:
        raise HTTPException(status_code=400, detail="Немає фото для надсилання")
    if not TELEGRAM_TOKEN or not ADMIN_CHAT_ID:
        raise HTTPException(status_code=503, detail="Надсилання фото тимчасово недоступне")

    found = _find_order_for_photos(order_number)
    if not found:
        raise HTTPException(status_code=404, detail="Замовлення не знайдено")
    ws, headers, row_number, row, tg_idx = found
    owner = row[tg_idx].strip() if len(row) > tg_idx else ""
    if owner != str(tg_user.get("id")):
        raise HTTPException(status_code=403, detail="Це не Ваше замовлення")

    images = [img for img in images if len(img) <= PHOTO_UPLOAD_MAX_CHARS]
    if not images:
        raise HTTPException(status_code=413, detail="Фото завелике")
    background.add_task(_store_client_photos, ws, headers, row_number, row, order_number, images, tg_user)
    return {"status": "ok", "saved": len(images)}


def _store_client_photos(ws, headers, row_number, row, order_number, images, tg_user):
    import base64

    try:
        name = " ".join(filter(None, [tg_user.get("first_name"), tg_user.get("last_name")])) or "Клієнт"
        username = tg_user.get("username") or ""
        caption = (
            f"📎 <b>Клієнт додав фото до замовлення {esc(order_number)}</b> (Mini App)\n"
            f"{esc(name)}" + (f" (@{esc(username)})" if username else "")
        )
        file_ids = []
        for i, image in enumerate(images):
            if len(image) > PHOTO_UPLOAD_MAX_CHARS:
                continue
            try:
                raw = base64.b64decode(image.split(",", 1)[-1], validate=False)
                file_ids.append(_send_photo_to_admin(raw, caption if not file_ids else ""))
            except Exception as e:
                logging.warning("Фото %s від клієнта не надіслано: %s", i + 1, str(e)[:200])
        if not file_ids:
            send_tg_message(ADMIN_CHAT_ID, f"⚠️ Клієнт надсилав фото до {esc(order_number)}, але їх не вдалося передати.")
            return

        col = _column_index(ws, headers, "Фото клієнта")
        existing = (row[col] if len(row) > col else "").split()
        ws.update_cell(row_number, col + 1, " ".join(existing + file_ids))
        if ws is sheet_orders:
            link_col = _column_index(ws, headers, PHOTO_LINK_COL)
            if not (len(row) > link_col and row[link_col].strip()):
                ws.update_cell(
                    row_number, link_col + 1,
                    f"{PHOTO_VIEW_BASE}/photos/{order_number}?s={photo_signature(order_number)}",
                )
    except Exception:
        logging.error("Фото клієнта до %s не збережено", order_number, exc_info=True)


import os

if __name__ == "__main__":
    # Ловим порт, который выдает Render, либо ставим 10000 для локальных тестов
    port = int(os.environ.get("PORT", 10000))
    uvicorn.run(app, host="0.0.0.0", port=port)