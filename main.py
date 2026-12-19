import os
import asyncio
import logging
import datetime
import time
import json
from copy import deepcopy
from uuid import uuid4
from zoneinfo import ZoneInfo
from threading import Thread, Lock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import gspread
from oauth2client.service_account import ServiceAccountCredentials
from telegram import (
    Update, ReplyKeyboardMarkup, ReplyKeyboardRemove, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton,
    InputMediaPhoto, InputMediaVideo, InputMediaDocument,
)
from telegram.error import TelegramError
from telegram.ext import (
    Application, CommandHandler, MessageHandler, CallbackQueryHandler,
    ContextTypes, filters,
)


# ==================================================
# НАСТРОЙКИ
# ==================================================

BOT_TOKEN = os.environ.get("BOT_TOKEN")
ADMIN_CHAT_ID = 1112183569
MANAGER_FORUM_ID = int(os.environ.get("MANAGER_FORUM_ID") or "0")
MANAGER_USER_IDS = {ADMIN_CHAT_ID} | {
    int(value.strip()) for value in os.environ.get("MANAGER_USER_IDS", "").split(",")
    if value.strip()
}

SHEET_ID = "19klP5Uw-_gLe8LS9N5-dzs_53qhAucQisACPMGLbpzs"
WORKSHEET_NAME = "Запросы"
STATE_SHEET = "_bot_state"
REQUEST_HEADERS = ["Telegram username", "Telegram ID", "ID заявки"]
GOOGLE_CREDENTIALS_FILE = "/etc/secrets/service_account.json"

TIMEZONE = ZoneInfo("Europe/Chisinau")
WATCHDOG_INTERVAL = 60
WATCHDOG_MAX_FAILURES = 3
WATCHDOG_STALE_SECONDS = 180

SOURCE_NAMES = {
    "instagram": "Instagram", "facebook": "Facebook", "tiktok": "TikTok",
    "google": "Google", "whatsapp": "WhatsApp", "shop_qr": "QR в магазине",
    "card": "Визитка",
}


def get_source(context):
    if context.args:
        source_code = context.args[0].strip().lower()
        return SOURCE_NAMES.get(source_code, source_code)
    return "Telegram / прямой"


def get_request_keyboard(request_id, *, previous=False):
    if previous:
        button = InlineKeyboardButton("➕ Добавить к заявке", callback_data=f"add_more:{request_id}")
    else:
        button = InlineKeyboardButton("🆕 Новый запрос", callback_data=f"new_request:{request_id}")
    return InlineKeyboardMarkup([[button]])


def get_reply_keyboard(client_chat_id):
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(
            "💬 Ответить клиенту", callback_data=f"reply:{int(client_chat_id)}"
        )
    ]])


logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

# ==================================================
# HEALTH SERVER / WATCHDOG
# ==================================================

health_lock = Lock()
health_state = {
    "started": False,
    "telegram_ok": False,
    "last_watchdog_ok": 0.0,
    "failures": 0,
}


def set_health(**kwargs):
    with health_lock:
        health_state.update(kwargs)


def get_health():
    with health_lock:
        return dict(health_state)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        state = get_health()
        watchdog_fresh = (
            state["last_watchdog_ok"] > 0
            and time.monotonic() - state["last_watchdog_ok"] < WATCHDOG_STALE_SECONDS
        )
        healthy = state["started"] and state["telegram_ok"] and watchdog_fresh
        status = 200 if healthy else 503
        body = (
            "OK - AutoPartsBot and Telegram are healthy"
            if healthy else "ERROR - AutoPartsBot Telegram health check failed"
        )
        self.send_response(status)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode("utf-8"))

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    Thread(target=server.serve_forever, daemon=True).start()
    logger.info("Health server запущен на порту %s", port)


# ==================================================
# GOOGLE SHEETS
# ==================================================

class SheetsStore:
    """Служебный лист хранит по одной записи на приватный чат."""

    def __init__(self):
        credentials = ServiceAccountCredentials.from_json_keyfile_name(
            GOOGLE_CREDENTIALS_FILE,
            ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"],
        )
        self.book = gspread.authorize(credentials).open_by_key(SHEET_ID)
        try:
            self.state = self.book.worksheet(STATE_SHEET)
        except gspread.WorksheetNotFound:
            self.book.batch_update({"requests": [{"addSheet": {"properties": {
                "title": STATE_SHEET, "hidden": True, "gridProperties": {"columnCount": 2},
            }}}]})
            self.state = self.book.worksheet(STATE_SHEET)
        self.requests = self.book.worksheet(WORKSHEET_NAME)
        self.prepare_request_sheet()

    def prepare_request_sheet(self):
        meta = self.book.fetch_sheet_metadata(params={
            "fields": "sheets(properties(sheetId,gridProperties),basicFilter,tables(name))",
        })
        sheet_id = self.requests.id
        info = next(s for s in meta["sheets"] if s["properties"]["sheetId"] == sheet_id)
        if info.get("tables"):
            raise ValueError("На листе «Запросы» обнаружена встроенная таблица")
        rows = self.requests.get("M1:O1", value_render_option="FORMULA")
        current = rows[0] if rows else []
        current = list(current) + [""] * (3 - len(current))
        if any(value and value != label for value, label in zip(current, REQUEST_HEADERS)):
            raise ValueError("Столбцы M–O заняты другими заголовками")
        if current == REQUEST_HEADERS:
            return
        updates = [{"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": 0, "columnIndex": 12},
            "rows": [{"values": [{"userEnteredValue": {"stringValue": label}}
                                 for label in REQUEST_HEADERS]}],
            "fields": "userEnteredValue",
        }}, {"repeatCell": {
            "range": {"sheetId": sheet_id, "startColumnIndex": 0, "endColumnIndex": 15},
            "cell": {"userEnteredFormat": {"wrapStrategy": "WRAP"}},
            "fields": "userEnteredFormat.wrapStrategy",
        }}, {"updateDimensionProperties": {
            "range": {"sheetId": sheet_id, "dimension": "COLUMNS",
                      "startIndex": 12, "endIndex": 15},
            "properties": {"pixelSize": 165},
            "fields": "pixelSize",
        }}]
        if not info["properties"]["gridProperties"].get("frozenRowCount"):
            updates.append({"updateSheetProperties": {
                "properties": {"sheetId": sheet_id, "gridProperties": {"frozenRowCount": 1}},
                "fields": "gridProperties.frozenRowCount",
            }})
        if not info.get("basicFilter"):
            updates.append({"setBasicFilter": {"filter": {"range": {
                "sheetId": sheet_id, "startRowIndex": 0, "startColumnIndex": 0,
                "endColumnIndex": 15,
            }}}})
        elif info["basicFilter"]["range"].get("endColumnIndex", 15) < 15:
            existing_filter = info["basicFilter"]
            existing_filter["range"]["endColumnIndex"] = 15
            updates.append({"setBasicFilter": {"filter": existing_filter}})
        self.book.batch_update({"requests": updates})

    def load(self):
        return {
            int(row[0]): json.loads(row[1])
            for row in self.state.get_all_values()
            if len(row) == 2 and row[0] and row[1]
        }

    def save(self, chat_id, record):
        key = str(chat_id)
        payload = json.dumps(record, ensure_ascii=False)
        if len(payload.encode("utf-16-le")) // 2 > 49_000:
            raise ValueError("Состояние диалога превышает лимит ячейки")
        matches = [i for i, value in enumerate(self.state.col_values(1), 1) if value == key]
        if matches:
            self.state.update(values=[[payload]], range_name=f"B{matches[-1]}", raw=True)
        else:
            self.state.append_row([key, payload], value_input_option="RAW")

    def request_row(self, request_id, chat_id):
        matches = [
            i for i, value in enumerate(self.requests.col_values(15), 1)
            if i > 1 and value == request_id
        ]
        if not matches:
            return None
        if len(matches) != 1:
            raise ValueError("Найден повторяющийся номер заявки")
        row = matches[0]
        if str(self.requests.acell(f"N{row}").value) != str(chat_id):
            raise ValueError("Заявка принадлежит другому чату")
        return row

    def append_request(self, request_id, chat_id, data):
        if self.request_row(request_id, chat_id):
            return
        self.book.batch_update({"requests": [{"appendCells": {
            "sheetId": self.requests.id,
            "rows": [{"values": [
                {"userEnteredValue": {"stringValue": str(value)}} for value in data
            ]}],
            "fields": "userEnteredValue",
        }}]})

    def add_to_request(self, request_id, chat_id, operation_id, addition):
        row = self.request_row(request_id, chat_id)
        if not row:
            raise ValueError("Не найдена строка заявки")
        suffix = f"\nДополнение [{operation_id}]: {addition}"
        current = self.requests.acell(f"H{row}").value or ""
        marker = f"\nДополнение [{operation_id}]: "
        if marker not in current:
            rows = self.requests.get(f"N{row}:O{row}")
            if not rows or [str(value) for value in rows[0]] != [str(chat_id), request_id]:
                raise ValueError("Строка заявки переместилась, повторите запись")
            updated_parts = current + suffix
            if len(updated_parts.encode("utf-16-le")) // 2 > 49_000:
                raise ValueError("В поле запчастей больше нет места")
            self.requests.update(values=[[updated_parts]], range_name=f"H{row}", raw=True)


async def store_call(context, method, *args):
    async with context.bot_data["sheets_lock"]:
        return await asyncio.to_thread(getattr(context.bot_data["store"], method), *args)


async def checkpoint(context, chat_id, record):
    await store_call(context, "save", chat_id, record)
    context.bot_data["records"][chat_id] = deepcopy(record)


def get_record(update, context):
    return deepcopy(context.bot_data["records"].get(update.effective_chat.id, {}))


async def report_sheet_error(context, chat_id, operation, request_id=None):
    logger.exception("Сбой Google Sheets: %s", operation)
    try:
        await context.bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=f"⚠️ Google Sheets: {operation}\nTelegram ID: {chat_id}\n"
                 f"Заявка: {request_id or 'ещё не назначена'}",
        )
    except Exception:
        logger.exception("Не удалось предупредить администратора")


# ==================================================
# СОСТОЯНИЯ ДИАЛОГА
# ==================================================

(
    MARK, MODEL, YEAR, ENGINE, FUEL, VIN, PARTS, PHONE, CLIENT, CITY, ADD_MORE,
) = range(11)


async def begin_request(message, context, source):
    chat_id = message.chat_id
    record = deepcopy(context.bot_data["records"].get(chat_id, {}))
    if record.get("pending_addition"):
        await message.reply_text("Сначала отправьте /retry_addition, чтобы сохранить дополнение.")
        return
    previous = record.get("latest") if not record.get("draft") else None
    record.update(step=MARK, draft={"source": source, "request_id": uuid4().hex})
    record.pop("addition", None)
    record.pop("pending_addition", None)
    try:
        await checkpoint(context, chat_id, record)
    except Exception:
        await report_sheet_error(context, chat_id, "не удалось открыть анкету")
        await message.reply_text("Анкету не удалось открыть. Попробуйте ещё раз немного позже.")
        return
    if previous:
        try:
            await show_previous_request(message, context, previous)
        except TelegramError:
            logger.exception("Не удалось показать предыдущую заявку")
        if previous.get("confirmation_pinned") and previous.get("confirmation_id"):
            try:
                await context.bot.unpin_chat_message(
                    chat_id=chat_id, message_id=previous["confirmation_id"],
                )
            except TelegramError:
                logger.warning("Не удалось снять закреп заявки", exc_info=True)
    await message.reply_text(
        "Добро пожаловать в магазин!\n\n"
        "Для подбора запчастей укажите марку автомобиля:",
        reply_markup=ReplyKeyboardRemove(),
    )


async def show_previous_request(message, context, request):
    request_id = request["request_id"]
    vehicle = " ".join(
        " ".join(request.get(key, "").split())[:60] for key in ("mark", "model")
    ).strip()
    details = " · ".join(filter(None, (vehicle, request.get("submitted_at"), f"№ {request_id[:8]}")))
    text = f"Предыдущая заявка\n{details}"
    parts = " ".join(request.get("parts", "").split())
    if parts:
        text += "\n" + (parts[:240] + "…" if len(parts) > 240 else parts)
    keyboard = get_request_keyboard(request_id, previous=True)
    confirmation_id = request.get("confirmation_id")
    if confirmation_id:
        try:
            await context.bot.edit_message_text(
                chat_id=message.chat_id, message_id=confirmation_id, text=text, reply_markup=keyboard,
            )
            return
        except TelegramError:
            logger.warning("Не удалось обновить карточку предыдущей заявки %s", request_id, exc_info=True)
    await message.reply_text(text, reply_markup=keyboard)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    source = get_source(context)
    logger.info(
        "Получен /start от Telegram ID %s | Источник: %s",
        update.effective_user.id, source,
    )
    return await begin_request(update.message, context, source)


async def new_request_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_chat is None or update.effective_chat.type != "private":
        await query.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    record = get_record(update, context)
    request_id = query.data.partition(":")[2]
    if record.get("draft"):
        await query.answer("Новая анкета уже открыта.", show_alert=True)
        return
    if request_id and request_id != record.get("latest", {}).get("request_id"):
        await query.answer("Откройте кнопку под текущей заявкой.", show_alert=True)
        return
    await query.answer()
    source = (record.get("draft") or record.get("latest") or {}).get("source", "Telegram / прямой")
    logger.info(
        "Новый запрос по кнопке | Telegram ID %s | Источник: %s",
        update.effective_user.id, source,
    )
    await begin_request(query.message, context, source)


async def advance(update, context, draft, step):
    record = get_record(update, context)
    record.update(draft=draft, step=step)
    try:
        await checkpoint(context, update.effective_chat.id, record)
    except Exception:
        await report_sheet_error(context, update.effective_chat.id, "не удалось сохранить шаг анкеты")
        await update.message.reply_text("Не удалось сохранить ответ. Повторите его немного позже.")
        return False
    return True


async def get_mark(update, context, draft):
    draft["mark"] = update.message.text.strip()
    if not await advance(update, context, draft, MODEL):
        return
    await update.message.reply_text("Введите модель автомобиля:")


async def get_model(update, context, draft):
    draft["model"] = update.message.text.strip()
    if not await advance(update, context, draft, YEAR):
        return
    await update.message.reply_text("Введите год выпуска:")


async def get_year(update, context, draft):
    draft["year"] = update.message.text.strip()
    if not await advance(update, context, draft, ENGINE):
        return
    await update.message.reply_text("Введите объём двигателя (например, 1.6):")


async def get_engine(update, context, draft):
    draft["engine"] = update.message.text.strip()
    keyboard = [["Бензин", "Дизель"], ["Газ", "Электричество"]]
    if not await advance(update, context, draft, FUEL):
        return
    await update.message.reply_text(
        "Выберите тип топлива:",
        reply_markup=ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=True),
    )


async def get_fuel(update, context, draft):
    draft["fuel"] = update.message.text.strip()
    if not await advance(update, context, draft, VIN):
        return
    await update.message.reply_text(
        "Введите VIN автомобиля:", reply_markup=ReplyKeyboardRemove()
    )


async def get_vin(update, context, draft):
    draft["vin"] = update.message.text.strip().upper()
    if not await advance(update, context, draft, PARTS):
        return
    await update.message.reply_text(
        "Какие запчасти Вас интересуют?\n\n"
        "Укажите названия или артикулы, если они Вам известны:"
    )


async def get_parts(update, context, draft):
    draft["parts"] = update.message.text.strip()
    phone_keyboard = ReplyKeyboardMarkup(
        [[KeyboardButton("📱 Отправить номер телефона", request_contact=True)]],
        resize_keyboard=True, one_time_keyboard=True,
    )
    if not await advance(update, context, draft, PHONE):
        return
    await update.message.reply_text(
        "Укажите Ваш контактный номер телефона.\n\n"
        "Можно ввести номер вручную или нажать кнопку ниже:",
        reply_markup=phone_keyboard,
    )


async def get_phone(update, context, draft):
    phone = update.message.contact.phone_number if update.message.contact else update.message.text.strip()
    phone = phone.replace(" ", "")
    if phone.startswith("373"):
        phone = "+" + phone
    draft["phone"] = phone
    if not await advance(update, context, draft, CLIENT):
        return
    await update.message.reply_text("Как к Вам обращаться?", reply_markup=ReplyKeyboardRemove())


async def get_client(update, context, draft):
    draft["client"] = update.message.text.strip()
    if not await advance(update, context, draft, CITY):
        return
    await update.message.reply_text("Укажите Ваш город:")


async def get_city(update, context, draft):
    user = update.effective_user
    client_chat_id = update.effective_chat.id
    record = get_record(update, context)
    request_id = draft["request_id"]
    if "submitted_at" not in draft:
        draft["city"] = update.message.text.strip()
        draft["submitted_at"] = datetime.datetime.now(TIMEZONE).strftime("%d.%m.%Y %H:%M")
        draft["username"] = f"@{user.username}" if user.username else ""
    telegram_user = f"@{user.username}" if user.username else (user.full_name or str(user.id))
    source = draft["source"]
    data = [
        draft["submitted_at"], draft["mark"], draft["model"],
        draft["year"], draft["engine"], draft["fuel"], draft["vin"],
        draft["parts"], draft["phone"], draft["client"], draft["city"], source,
        draft["username"], client_chat_id, request_id,
    ]
    try:
        record.update(draft=dict(draft), step=CITY)
        await checkpoint(context, client_chat_id, record)
        await store_call(context, "append_request", request_id, client_chat_id, data)
        record.pop("draft", None)
        record.pop("addition", None)
        record.update(latest=dict(draft), step=ADD_MORE)
        await checkpoint(context, client_chat_id, record)
        logger.info("Новый запрос записан в Google Sheets | Источник: %s", source)
    except Exception:
        await report_sheet_error(context, client_chat_id, "не удалось завершить сохранение заявки", request_id)
        await update.message.reply_text(
            "Не удалось подтвердить сохранение заявки. "
            "Отправьте город ещё раз, чтобы повторить запись.",
            reply_markup=ReplyKeyboardRemove(),
        )
        return

    admin_message = (
        "🔔 НОВЫЙ ЗАПРОС\n\n"
        f"👤 Клиент: {draft['client']}\n"
        f"📞 Телефон: {draft['phone']}\n"
        f"📍 Город: {draft['city']}\n"
        f"📊 Источник: {source}\n"
        f"💬 Telegram: {telegram_user}\n"
        f"🆔 Telegram ID: {client_chat_id}\n\n"
        f"📋 ID заявки: {request_id}\n\n"
        f"🚗 Марка: {draft['mark']}\n"
        f"🚘 Модель: {draft['model']}\n"
        f"📅 Год: {draft['year']}\n"
        f"⚙️ Двигатель: {draft['engine']}\n"
        f"⛽ Топливо: {draft['fuel']}\n"
        f"🔢 VIN: {draft['vin']}\n\n"
        "🔧 Запчасти:\n"
        f"{draft['parts']}"
    )
    try:
        topic = await customer_topic(context, client_chat_id, user)
        if topic:
            try:
                await send_text(context.bot, MANAGER_FORUM_ID, admin_message, thread_id=topic)
            except Exception:
                logger.exception("Не удалось опубликовать заявку в теме")
                topic = None
        if not topic:
            await send_text(context.bot, ADMIN_CHAT_ID, admin_message, get_reply_keyboard(client_chat_id))
            context.bot_data["last_admin_thread"] = (client_chat_id, request_id)
    except Exception:
        logger.exception("Не удалось отправить уведомление администратору")

    confirmation = await update.message.reply_text(
        "✅ Спасибо! Ваш запрос отправлен.\n\n"
        "Пишите менеджеру прямо сюда. Можно отправить текст или фото.",
        reply_markup=get_request_keyboard(request_id),
    )
    await pin_current_request(update.message, context, confirmation.message_id)


async def pin_current_request(message, context, confirmation_id=None):
    chat_id = message.chat_id
    record = get_record_for_chat(context, chat_id)
    latest = record.get("latest")
    if not latest or record.get("draft") or latest.get("confirmation_pinned"):
        return
    saved_confirmation_id = latest.get("confirmation_id")
    try:
        confirmation_id = confirmation_id or saved_confirmation_id
        if not confirmation_id:
            confirmation = await message.reply_text(
                "🆕 Новый запрос\nПишите менеджеру прямо сюда.",
                reply_markup=get_request_keyboard(latest["request_id"]),
            )
            confirmation_id = confirmation.message_id
        latest["confirmation_id"] = confirmation_id
        await context.bot.pin_chat_message(chat_id=chat_id, message_id=confirmation_id, disable_notification=True)
        latest["confirmation_pinned"] = True
    except TelegramError:
        logger.warning("Не удалось закрепить кнопку новой заявки", exc_info=True)
        if not confirmation_id or confirmation_id == saved_confirmation_id:
            return
    try:
        await checkpoint(context, chat_id, record)
    except Exception:
        logger.exception("Не удалось сохранить закреп заявки %s", latest["request_id"])


async def add_more_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_chat is None or update.effective_chat.type != "private":
        await query.answer("Откройте личный чат с ботом.", show_alert=True)
        return
    chat_id = update.effective_chat.id
    record = get_record(update, context)
    request_id = query.data.partition(":")[2]
    if not request_id:
        await query.answer("Для старой заявки напишите менеджеру обычным сообщением.", show_alert=True)
        return
    if request_id == record.get("latest", {}).get("request_id") and not record.get("draft"):
        await query.answer("По текущей заявке просто напишите в чат.", show_alert=True)
        return
    await query.answer()
    try:
        if record.get("pending_addition"):
            await query.message.reply_text("Сначала отправьте /retry_addition для повторной записи.")
            return
        if not await store_call(context, "request_row", request_id, chat_id):
            await query.message.reply_text("Эта заявка не найдена. Напишите менеджеру обычным сообщением.")
            return
        record["addition"] = request_id
        await checkpoint(context, chat_id, record)
    except Exception:
        await report_sheet_error(context, chat_id, "не удалось открыть дополнение", request_id)
        await query.message.reply_text("Не удалось открыть дополнение. Попробуйте ещё раз.")
        return
    await query.message.reply_text("Укажите дополнительные запчасти или напишите комментарий:")


async def check_manager_forum(bot, group_id):
    chat = await bot.get_chat(group_id)
    if not chat.is_forum or chat.type != "supergroup":
        raise ValueError("В группе менеджеров должны быть включены темы")
    extra = chat.api_kwargs or {}
    if chat.username or getattr(chat, "active_usernames", None) or extra.get("active_usernames"):
        raise ValueError("Группа менеджеров должна быть закрытой")
    member = await bot.get_chat_member(group_id, bot.id)
    if member.status != "administrator" or not member.can_manage_topics:
        raise ValueError("Боту нужно право управления темами")


async def customer_topic(context, chat_id, user):
    if not MANAGER_FORUM_ID:
        return None
    try:
        await check_manager_forum(context.bot, MANAGER_FORUM_ID)
        record = get_record_for_chat(context, chat_id)
        binding = record.get("manager_topic", {})
        if binding.get("group") == MANAGER_FORUM_ID:
            thread = binding["thread"]
            if forum_customer(context, thread) == chat_id:
                return thread
            raise ValueError("Неоднозначная привязка темы клиента")
        pending = context.bot_data.setdefault("uncommitted_topics", {})
        if chat_id not in pending:
            name = " ".join((record.get("latest", {}).get("client") or user.full_name or "Клиент").split())
            label = f"@{user.username}" if user.username else f"ID {chat_id}"
            topic = await context.bot.create_forum_topic(
                MANAGER_FORUM_ID, f"{name[:43]} · {label[:45]}",
            )
            pending[chat_id] = topic.message_thread_id
        thread = pending[chat_id]
        if thread <= 1 or forum_customer(context, thread) is not None:
            raise ValueError("Неоднозначная тема клиента")
        record["manager_topic"] = {"group": MANAGER_FORUM_ID, "thread": thread}
        record.pop("assigned_manager", None)
        record.pop("assignment_id", None)
        record.pop("manager_control_id", None)
        record.pop("assigned_manager_name", None)
        await checkpoint(context, chat_id, record)
        pending.pop(chat_id)
        try:
            await context.bot.send_message(
                chat_id=MANAGER_FORUM_ID, message_thread_id=thread, protect_content=True,
                text="Сообщения из этой темы бот отправляет клиенту.",
                reply_markup=manager_topic_keyboard(),
            )
        except Exception:
            logger.exception("Не удалось отправить подсказку в тему")
        return thread
    except Exception:
        logger.exception("Тема клиента недоступна, используется личный чат администратора")
        return None


def admin_notice_header(context, title, thread, data, user):
    name = " ".join((data.get("client") or user.full_name or str(user.id)).split())[:80]
    lines = [f"{title} · {name}"]
    if context.bot_data.get("last_admin_thread") != thread:
        contact = f"@{user.username}" if user.username else f"Telegram ID {user.id}"
        if data.get("phone"):
            contact += f" · {data['phone'][:40]}"
        if thread[1]:
            contact += f" · Заявка {thread[1][:8]}"
        lines.append(contact)
    return "\n".join(lines)


def media_input(message):
    if message.photo:
        return InputMediaPhoto(message.photo[-1].file_id, caption=message.caption)
    if message.video:
        return InputMediaVideo(message.video.file_id, caption=message.caption)
    return InputMediaDocument(message.document.file_id, caption=message.caption)


async def send_text(bot, chat_id, text, keyboard=None, thread_id=None):
    # Запас по длине учитывает и эмодзи, и заголовок сообщения.
    for offset in range(0, len(text), 1900):
        await bot.send_message(
            chat_id=chat_id, text=text[offset:offset + 1900],
            reply_markup=keyboard if offset == 0 else None,
            message_thread_id=thread_id, protect_content=bool(thread_id),
        )


async def copy_attachments(bot, destination, messages, reply_to=None, thread_id=None):
    if len(messages) > 1 and all(m.photo or m.video or m.document for m in messages):
        await bot.send_media_group(
            chat_id=destination, media=[media_input(m) for m in messages],
            reply_to_message_id=reply_to,
            message_thread_id=thread_id, protect_content=bool(thread_id),
        )
        return
    for message in messages:
        await bot.copy_message(
            chat_id=destination, from_chat_id=message.chat_id,
            message_id=message.message_id, reply_to_message_id=reply_to,
            message_thread_id=thread_id, protect_content=bool(thread_id),
        )


async def relay_client(context, messages, user, record):
    message = messages[0]
    chat_id = message.chat_id
    latest = record.get("latest", {})
    request_id = record.get("addition")
    is_attachment = message.text is None
    content = "\n".join(m.text or m.caption or "" for m in messages).strip()
    if is_attachment:
        content = f"Вложения: {len(messages)}" + (f"\n{content}" if content else "")
    if request_id:
        operation = str(message.media_group_id or message.message_id)
        current = get_record_for_chat(context, chat_id)
        pending = current.get("pending_addition")
        if pending:
            await message.reply_text("Сначала отправьте /retry_addition для повторной записи.")
            return
        if current.get("addition") != request_id:
            await message.reply_text("Выбранная заявка изменилась. Нажмите кнопку дополнения ещё раз.")
            return
        current["pending_addition"] = {
            "operation": operation, "content": content,
            "message_ids": [m.message_id for m in messages] if is_attachment else [],
        }
        try:
            await checkpoint(context, chat_id, current)
        except Exception:
            await report_sheet_error(context, chat_id, "не удалось сохранить черновик дополнения", request_id)
            await message.reply_text("Дополнение не сохранилось. Отправьте его ещё раз.")
            return
        await finish_addition(context, message, user, current, messages)
        return

    topic = await customer_topic(context, chat_id, user)
    if topic:
        try:
            await copy_attachments(context.bot, MANAGER_FORUM_ID, messages, thread_id=topic)
        except Exception:
            logger.exception("Не удалось доставить сообщение в тему менеджеров")
            await message.reply_text("Доставка сообщения не подтверждена. Попробуйте ещё раз.")
        else:
            await pin_current_request(message, context)
        return

    keyboard = get_reply_keyboard(chat_id)
    thread = (chat_id, latest.get("request_id"))
    header = admin_notice_header(context, "💬 Сообщение", thread, latest, user)
    try:
        if is_attachment:
            notice = await context.bot.send_message(
                chat_id=ADMIN_CHAT_ID,
                text=header,
                reply_markup=keyboard,
            )
            await copy_attachments(context.bot, ADMIN_CHAT_ID, messages, notice.message_id)
        else:
            await send_text(
                context.bot, ADMIN_CHAT_ID,
                f"{header}\n{content}",
                keyboard,
            )
    except Exception:
        logger.exception("Не удалось доставить сообщение клиента")
        await message.reply_text("Доставка сообщения не подтверждена. Попробуйте ещё раз.")
        return
    context.bot_data["last_admin_thread"] = thread
    await pin_current_request(message, context)
    await message.reply_text(
        "✅ Ваше сообщение отправлено менеджеру.",
    )


def get_record_for_chat(context, chat_id):
    return deepcopy(context.bot_data["records"].get(chat_id, {}))


async def finish_addition(context, message, user, record, messages=()):
    request_id = record["addition"]
    pending = record["pending_addition"]
    chat_id = message.chat_id
    try:
        await store_call(
            context, "add_to_request", request_id, chat_id, pending["operation"], pending["content"],
        )
        record.pop("pending_addition")
        record.pop("addition")
        await checkpoint(context, chat_id, record)
    except Exception:
        await report_sheet_error(context, chat_id, "не удалось завершить запись дополнения", request_id)
        await message.reply_text("Запись дополнения не подтверждена. Для повтора отправьте /retry_addition.")
        return
    topic = await customer_topic(context, chat_id, user)
    destination = MANAGER_FORUM_ID if topic else ADMIN_CHAT_ID
    keyboard = None if topic else get_reply_keyboard(chat_id)
    thread = (chat_id, request_id)
    latest = record.get("latest", {})
    data = latest if latest.get("request_id") == request_id else {}
    header = "📝 К заявке " + request_id[:8] if topic else admin_notice_header(
        context, "📝 Дополнение", thread, data, user,
    )
    try:
        await send_text(
            context.bot, destination,
            header if pending["message_ids"] else f"{header}\n{pending['content']}",
            keyboard, thread_id=topic,
        )
        if messages and pending["message_ids"]:
            await copy_attachments(context.bot, destination, messages, thread_id=topic)
        elif pending["message_ids"]:
            for message_id in pending["message_ids"]:
                await context.bot.copy_message(
                    chat_id=destination, from_chat_id=chat_id, message_id=message_id,
                    message_thread_id=topic, protect_content=bool(topic),
                )
    except Exception:
        logger.exception("Дополнение сохранено, доставка уведомления не подтверждена")
        await message.reply_text("Дополнение сохранено. Доставка уведомления менеджеру не подтверждена.")
        return
    context.bot_data["last_admin_thread"] = thread
    await message.reply_text("Добавлено к заявке")


async def retry_addition(update, context):
    record = get_record(update, context)
    if record.get("pending_addition"):
        await finish_addition(context, update.message, update.effective_user, record)
    else:
        await update.message.reply_text("Дополнений, ожидающих записи, нет.")


# ==================================================
# ОТВЕТ АДМИНИСТРАТОРА КЛИЕНТУ
# ==================================================

async def reply_to_client_button(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    if update.effective_chat is None or update.effective_chat.id != ADMIN_CHAT_ID or query.from_user.id != ADMIN_CHAT_ID:
        await query.answer("Эта кнопка доступна только администратору.", show_alert=True)
        return
    await query.answer()
    try:
        client_chat_id = int(query.data.split(":", 1)[1])
    except (ValueError, IndexError):
        logger.warning("Некорректный callback ответа: %r", query.data)
        await query.message.reply_text("Не удалось определить клиента для ответа.")
        return
    if client_chat_id == ADMIN_CHAT_ID:
        await query.message.reply_text("Для проверки ответа используйте отдельный аккаунт клиента.")
        return
    context.user_data["reply_choice"] = (client_chat_id, uuid4().hex)
    await query.message.reply_text(
        f"Отправьте текст или вложение клиенту (Telegram ID: {client_chat_id}).\n\n"
        "Чтобы отменить ответ, отправьте /cancel_reply."
    )


async def cancel_admin_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_user.id != ADMIN_CHAT_ID:
        return
    context.user_data.pop("reply_choice", None)
    await update.message.reply_text("Ответ клиенту отменён.")


async def send_admin_reply(context, messages, reply_choice):
    destination, _ = reply_choice
    message = messages[0]
    try:
        if message.text is not None:
            await send_text(context.bot, destination, "💬 EUROPAplus:\n\n" + message.text)
        else:
            await copy_attachments(context.bot, destination, messages)
    except Exception:
        logger.exception("Не удалось отправить ответ клиенту %s", destination)
        await message.reply_text("❌ Доставка ответа не подтверждена. Можно повторить или отправить /cancel_reply.")
        return
    if context.user_data.get("reply_choice") == reply_choice:
        context.user_data.pop("reply_choice")
    await message.reply_text(f"✅ Ответ отправлен клиенту (Telegram ID: {destination}).")


def forum_customer(context, thread):
    if not isinstance(thread, int) or thread <= 1:
        return None
    matches = [
        client_id for client_id, record in context.bot_data["records"].items()
        if client_id > 0 and record.get("manager_topic") == {
            "group": MANAGER_FORUM_ID, "thread": thread,
        }
    ]
    return matches[0] if len(matches) == 1 else None


def is_manager_topic(message, user):
    return (
        MANAGER_FORUM_ID and message and message.chat_id == MANAGER_FORUM_ID
        and message.is_topic_message
        and user and not user.is_bot and user.id in MANAGER_USER_IDS
    )


def manager_topic_keyboard(assignment_id=None):
    if assignment_id:
        button = InlineKeyboardButton("Освободить тему", callback_data=f"release_customer:{assignment_id}")
    else:
        button = InlineKeyboardButton("Взять в работу", callback_data="claim_customer")
    return InlineKeyboardMarkup([[button]])


async def manager_notice(context, thread, text, keyboard=None):
    await context.bot.send_message(
        chat_id=MANAGER_FORUM_ID, message_thread_id=thread, text=text, protect_content=True,
        reply_markup=keyboard,
    )


async def update_manager_control(context, thread, record):
    label = record.get("assigned_manager_name")
    text = f"👤 В работе · {label}" if label else (
        "👤 Тема в работе" if record.get("assigned_manager") else "Тема свободна."
    )
    keyboard = manager_topic_keyboard(record.get("assignment_id"))
    if record.get("manager_control_id"):
        try:
            await context.bot.edit_message_text(
                chat_id=MANAGER_FORUM_ID, message_id=record["manager_control_id"],
                text=text, reply_markup=keyboard,
            )
            return
        except TelegramError as error:
            if "message is not modified" in str(error).lower():
                return
            logger.warning("Не удалось обновить сообщение темы %s", thread, exc_info=True)
    await manager_notice(context, thread, text, keyboard)


async def send_forum_reply(context, messages, thread, manager_id, client_id):
    if forum_customer(context, thread) != client_id or manager_id not in MANAGER_USER_IDS:
        return
    record = get_record_for_chat(context, client_id)
    assigned = record.get("assigned_manager")
    if assigned and assigned != manager_id:
        await manager_notice(context, thread, "Тема уже в работе у другого менеджера.")
        return
    try:
        await check_manager_forum(context.bot, MANAGER_FORUM_ID)
        await copy_attachments(context.bot, client_id, messages)
    except Exception:
        logger.exception("Не удалось отправить ответ из темы")
        await manager_notice(context, thread, "Доставка клиенту не подтверждена. Повторите отправку.")


async def handle_forum_message_locked(update, context):
    message, user = update.message, update.effective_user
    if not is_manager_topic(message, user) or message.sender_chat:
        return
    thread = message.message_thread_id
    client_id = forum_customer(context, thread)
    if client_id is None:
        return
    if message.media_group_id:
        key = ("forum", thread, user.id, message.media_group_id)
        queue_album(context, key, message, forum_reply=(thread, user.id, client_id))
        return
    await send_forum_reply(context, [message], thread, user.id, client_id)


async def claim_customer(update, context):
    query = update.callback_query
    message, user = query.message, query.from_user
    if not is_manager_topic(message, user):
        await query.answer("Кнопка доступна менеджерам в теме клиента.", show_alert=True)
        return
    thread = message.message_thread_id
    client_id = forum_customer(context, thread)
    if client_id is None:
        await query.answer("К этой теме не привязан клиент.", show_alert=True)
        return
    record = get_record_for_chat(context, client_id)
    assigned = record.get("assigned_manager")
    if assigned and user.id not in {ADMIN_CHAT_ID, assigned}:
        await query.answer("Эта тема уже в работе.")
        return
    assignment_id = record.get("assignment_id")
    control_id = record.get("manager_control_id") or message.message_id
    if not assigned or not assignment_id or not record.get("manager_control_id"):
        assignment_id = assignment_id if assigned and assignment_id else uuid4().hex
        try:
            record.update(
                assigned_manager=assigned or user.id, assignment_id=assignment_id,
                manager_control_id=control_id,
            )
            if not assigned or user.id == assigned:
                record["assigned_manager_name"] = " ".join(user.full_name.split())[:80]
            await checkpoint(context, client_id, record)
        except Exception:
            await report_sheet_error(context, client_id, "не удалось назначить менеджера")
            await query.answer("Назначение не сохранилось.", show_alert=True)
            return
    await query.answer("Тема у вас в работе." if not assigned else None)
    await update_manager_control(context, thread, record)


async def release_customer(update, context):
    query = update.callback_query
    message = query.message if query else update.message
    user = update.effective_user
    if not is_manager_topic(message, user) or (not query and message.sender_chat):
        if query:
            await query.answer("Кнопка доступна менеджерам в теме клиента.", show_alert=True)
        return
    thread = message.message_thread_id
    client_id = forum_customer(context, thread)
    if client_id is None:
        if query:
            await query.answer("К этой теме не привязан клиент.", show_alert=True)
        return
    record = get_record_for_chat(context, client_id)
    assigned = record.get("assigned_manager")
    if not assigned or user.id not in {ADMIN_CHAT_ID, assigned}:
        if query:
            await query.answer("Освободить занятую тему может ответственный или администратор.", show_alert=True)
        return
    if query and query.data.partition(":")[2] != record.get("assignment_id"):
        await query.answer("Эта кнопка относится к прошлому назначению.", show_alert=True)
        return
    try:
        record.pop("assigned_manager")
        record.pop("assignment_id", None)
        record.pop("assigned_manager_name", None)
        await checkpoint(context, client_id, record)
    except Exception:
        await report_sheet_error(context, client_id, "не удалось снять назначение")
        error = "Не удалось снять назначение. Попробуйте ещё раз."
        if query:
            await query.answer(error, show_alert=True)
        else:
            await manager_notice(context, thread, error)
        return
    if query:
        await query.answer("Тема освобождена.")
    await update_manager_control(context, thread, record)


async def forum_id(update, context):
    chat = update.effective_chat
    if update.message.sender_chat or not chat.is_forum:
        return
    try:
        await check_manager_forum(context.bot, chat.id)
    except Exception:
        logger.exception("Группа не готова для режима менеджеров")
        await update.message.reply_text("Нужна закрытая группа с темами и право бота управлять темами.")
        return
    await update.message.reply_text(f"MANAGER_FORUM_ID={chat.id}")


QUESTION_HANDLERS = {
    MARK: get_mark, MODEL: get_model, YEAR: get_year, ENGINE: get_engine,
    FUEL: get_fuel, VIN: get_vin, PARTS: get_parts, PHONE: get_phone,
    CLIENT: get_client, CITY: get_city,
}


async def flush_album(context):
    key = context.job.data
    async with context.bot_data["routing_lock"]:
        albums = context.bot_data["albums"]
        album = albums.get(key)
        if album is None or album["job"] is not context.job:
            return
        albums.pop(key)
        messages = sorted(album["messages"].values(), key=lambda message: message.message_id)
        if album.get("forum_reply"):
            await send_forum_reply(context, messages, *album["forum_reply"])
        elif album["reply_choice"]:
            await send_admin_reply(context, messages, album["reply_choice"])
        else:
            await relay_client(context, messages, album["user"], album["record"])


def queue_album(context, key, message, **route):
    albums = context.bot_data["albums"]
    album = albums.get(key)
    if album is None:
        album = albums[key] = {"messages": {}, **route}
    else:
        album["job"].schedule_removal()
    album["messages"][message.message_id] = message
    album["job"] = context.job_queue.run_once(
        flush_album, 1.25, data=key, user_id=message.from_user.id, chat_id=message.chat_id,
    )


async def handle_message(update, context):
    message = update.message
    chat_id = message.chat_id
    async with context.bot_data["routing_lock"]:
        choice = context.user_data.get("reply_choice") if chat_id == ADMIN_CHAT_ID else None
        record = get_record(update, context)
        if chat_id == ADMIN_CHAT_ID and choice is None and "draft" not in record:
            pending_album = (chat_id, message.media_group_id) in context.bot_data["albums"]
            if not pending_album:
                await message.reply_text("Чтобы ответить, нажмите «💬 Ответить клиенту» под уведомлением.")
                return
        if message.media_group_id:
            key = (chat_id, message.media_group_id)
            queue_album(
                context, key, message, reply_choice=choice,
                record=record, user=update.effective_user,
            )
            return
        if choice:
            await send_admin_reply(context, [message], choice)
            return
        step = record.get("step")
        if step in QUESTION_HANDLERS and not record.get("addition"):
            if message.text is not None or (step == PHONE and message.contact):
                await QUESTION_HANDLERS[step](update, context, record["draft"])
                return
        if message.contact:
            await message.reply_text("Номер контакта принимается на шаге «Телефон».")
            return
        await relay_client(context, [message], update.effective_user, record)


def lock_route(handler):
    # Альбом обрабатывается задачей планировщика, поэтому он использует тот же
    # замок, что и кнопки, команды и обычные сообщения.
    async def handle(update, context):
        async with context.bot_data["routing_lock"]:
            await handler(update, context)
    return handle


async def watchdog(context: ContextTypes.DEFAULT_TYPE):
    try:
        await context.bot.get_me()
        set_health(telegram_ok=True, last_watchdog_ok=time.monotonic(), failures=0)
    except Exception:
        failures = get_health()["failures"] + 1
        set_health(telegram_ok=False, failures=failures)
        logger.exception("Watchdog: Telegram API недоступен (%s)", failures)
        if failures >= WATCHDOG_MAX_FAILURES:
            logger.critical("Watchdog: остановка процесса для перезапуска Render")
            context.application.bot_data["restart_requested"] = True
            context.application.stop_running()


async def post_init(application: Application):
    if application.job_queue is None:
        raise RuntimeError("Установите python-telegram-bot[job-queue] из requirements.txt")
    application.bot_data["sheets_lock"] = asyncio.Lock()
    application.bot_data["routing_lock"] = asyncio.Lock()
    application.bot_data["albums"] = {}
    try:
        store = await asyncio.to_thread(SheetsStore)
        application.bot_data["store"] = store
        application.bot_data["records"] = await asyncio.to_thread(store.load)
    except Exception:
        logger.exception("Не удалось загрузить постоянное состояние")
        try:
            await application.bot.send_message(
                chat_id=ADMIN_CHAT_ID, text="⚠️ Бот не запустился: недоступно состояние в Google Sheets.",
            )
        except Exception:
            logger.exception("Не удалось предупредить администратора")
        raise

    await application.bot.get_me()
    set_health(started=True, telegram_ok=True, last_watchdog_ok=time.monotonic(), failures=0)
    application.job_queue.run_repeating(
        watchdog, interval=WATCHDOG_INTERVAL, first=WATCHDOG_INTERVAL,
        name="telegram_watchdog",
    )
    logger.info("Telegram-бот успешно запущен")


async def error_handler(update, context):
    logger.error("Необработанная ошибка", exc_info=context.error)


def build_application(token):
    application = Application.builder().token(token).post_init(post_init).build()
    private = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
    admin = private & filters.Chat(ADMIN_CHAT_ID) & filters.User(ADMIN_CHAT_ID)
    media = filters.PHOTO | filters.VIDEO | filters.Document.ALL | filters.VOICE
    managers = filters.Chat(MANAGER_FORUM_ID) & filters.User(user_id=MANAGER_USER_IDS)
    application.add_handlers([
        CallbackQueryHandler(lock_route(reply_to_client_button), pattern=r"^reply:[1-9][0-9]{0,15}$"),
        CallbackQueryHandler(lock_route(new_request_button), pattern=r"^new_request(?::[a-f0-9]{32})?$"),
        CallbackQueryHandler(lock_route(add_more_button), pattern=r"^add_more(?::[a-f0-9]{32})?$"),
        CommandHandler("cancel_reply", lock_route(cancel_admin_reply), admin),
        CommandHandler("retry_addition", lock_route(retry_addition), private),
        CommandHandler("start", lock_route(start), private),
        CommandHandler("forum_id", forum_id,
                       filters.ChatType.SUPERGROUP & filters.User(ADMIN_CHAT_ID)),
        CommandHandler("release", lock_route(release_customer), managers),
        CallbackQueryHandler(lock_route(claim_customer), pattern=r"^claim_customer$"),
        CallbackQueryHandler(lock_route(release_customer), pattern=r"^release_customer:[a-f0-9]{32}$"),
        MessageHandler(
            managers & filters.UpdateType.MESSAGE & ~filters.COMMAND & (filters.TEXT | media),
            lock_route(handle_forum_message_locked),
        ),
        MessageHandler(
            private & ~filters.COMMAND
            & (filters.TEXT | filters.CONTACT | media),
            handle_message,
        ),
    ])
    application.add_error_handler(error_handler)
    return application


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Не задана переменная окружения BOT_TOKEN")
    start_health_server()
    application = build_application(BOT_TOKEN)
    application.run_polling(allowed_updates=["message", "callback_query"])
    if application.bot_data.get("restart_requested"):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
