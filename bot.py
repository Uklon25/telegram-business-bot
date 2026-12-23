"""Telegram Business bot: logs private chats to SQLite and notifies the owner.

Updates handled:
- business_connection
- business_message
- edited_business_message
- deleted_business_messages

Run locally:  python bot.py
Health check: GET http://0.0.0.0:${PORT:-8080}/  -> 200 OK
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import html
import json
import logging
import os
import time
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote

import aiohttp
import aiosqlite
from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramConflictError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    BusinessConnection,
    BusinessMessagesDeleted,
    CallbackQuery,
    ErrorEvent,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputFile,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)
from aiogram.utils.token import TokenValidationError
from dotenv import load_dotenv

logger = logging.getLogger("business_logger")

# Update types requested from Telegram getUpdates.
ALLOWED_UPDATES = [
    "message",
    "callback_query",
    "pre_checkout_query",
    "business_connection",
    "business_message",
    "edited_business_message",
    "deleted_business_messages",
]

TEXT_TYPE = "text"
OTHER_TYPE = "other"

MEDIA_LABELS = {
    "photo": "Фото",
    "video": "Видео",
    "voice": "ГС (голосовое)",
    "video_note": "Кружочек",
    "sticker": "Стикер",
    "document": "Документ",
    "animation": "GIF",
}
MEDIA_TYPES = frozenset(MEDIA_LABELS)

# Types that are forwarded to the owner's DM when the owner replies to them.
# (Bot API has no "disappearing" flag, so any owner reply to these types triggers it.)
REPLY_FORWARD_TYPES = frozenset({"photo", "video", "voice", "video_note"})

# ---------------------------------------------------------------------------
# Subscription (Telegram Stars)
# ---------------------------------------------------------------------------

MSK = timezone(timedelta(hours=3))
STARS_CURRENCY = "XTR"
EXPIRED_NOTICE_INTERVAL = 12 * 60 * 60  # remind an expired owner at most twice a day
BRAND_NAME = "Dialog Safe"
REFERRAL_BONUS_DAYS = 1
NEW_USER_TRIAL_DAYS = 7
OWNER_CHATS_PAGE_SIZE = 6
OWNER_CHAT_MESSAGES_PAGE_SIZE = 5
# Log-channel viewer (supergroup): compact pages so buttons stay readable.
LOG_CHATS_PAGE_SIZE = 6
LOG_CHAT_MESSAGES_PAGE_SIZE = 3
# Subscription expiry reminder: notify once when at most 1 day is left.
EXPIRY_REMINDER_WINDOW = 24 * 60 * 60
# How often background jobs (expiry reminders, retention) wake up.
BACKGROUND_CHECK_INTERVAL = 10 * 60
MESSAGE_RETENTION_INTERVAL = 6 * 60 * 60
# Delete saved messages older than this many days; 0 disables cleanup.
DEFAULT_MESSAGE_RETENTION_DAYS = 30
# Admin panel lists.
ADMIN_USERS_PAGE_SIZE = 10
ADMIN_PAYMENTS_PAGE_SIZE = 10
# Don't spam the owner: at most one error alert per minute.
ERROR_ALERT_INTERVAL = 60


@dataclass(frozen=True, slots=True)
class SubscriptionPlan:
    id: str
    title: str
    days: int
    stars: int
    discount: str = ""

    @property
    def button_text(self) -> str:
        text = f"{self.title} — {self.stars} Stars"
        if self.discount:
            text += f" ({self.discount})"
        return text


# Prices in Telegram Stars (XTR). Base price: 69 Stars per month.
#   3 months: 69 * 3 = 207 -> 190 (~8% off)
#   6 months: 69 * 6 = 414 -> 360 (~13% off)
#   12 months: 69 * 12 = 828 -> 687 (~17% off)
SUBSCRIPTION_PLANS: dict[str, SubscriptionPlan] = {
    "1m": SubscriptionPlan("1m", "1 месяц", 30, 69),
    "3m": SubscriptionPlan("3m", "3 месяца", 90, 190, "~8%"),
    "6m": SubscriptionPlan("6m", "6 месяцев", 180, 360, "~13%"),
    "12m": SubscriptionPlan("12m", "1 год", 365, 687, "~17%"),
}


@dataclass(frozen=True, slots=True)
class AdminGrantPlan:
    """A subscription term an admin can grant by user ID for free."""

    id: str
    title: str
    days: int = 0
    forever: bool = False

    @property
    def button_text(self) -> str:
        if self.forever:
            return "♾ Навсегда"
        return f"📅 {self.title}"


# Admin grant options: 1 month, 3 months, or forever.
ADMIN_GRANT_PLANS: dict[str, AdminGrantPlan] = {
    "1m": AdminGrantPlan("1m", "1 месяц", 30),
    "3m": AdminGrantPlan("3m", "3 месяца", 90),
    "forever": AdminGrantPlan("forever", "Навсегда", 0, True),
}


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Settings:
    bot_token: str
    owner_id: int
    port: int
    db_path: str
    turso_database_url: str = ""
    turso_auth_token: str = ""
    log_channel_id: int | None = None
    message_retention_days: int = DEFAULT_MESSAGE_RETENTION_DAYS


def normalize_turso_url(url: str) -> str:
    """Turn ``libsql://`` / ``turso://`` URLs into their HTTPS HTTP-API form."""
    raw = (url or "").strip().rstrip("/")
    if not raw:
        return ""
    lower = raw.lower()
    for prefix in ("libsql://", "turso://"):
        if lower.startswith(prefix):
            raw = "https://" + raw[len(prefix):]
            break
    if not raw.lower().startswith(("https://", "http://")):
        raise ValueError(
            "TURSO_DATABASE_URL должен начинаться с libsql://, turso:// или https://."
        )
    return raw


def load_settings() -> Settings:
    """Read configuration from environment (and .env for local runs)."""
    load_dotenv()

    bot_token = (os.getenv("BOT_TOKEN") or "").strip()
    owner_raw = (os.getenv("OWNER_ID") or "").strip()

    if not bot_token:
        raise ValueError("Не задан BOT_TOKEN. Укажите токен в .env или переменных окружения.")
    if not owner_raw:
        raise ValueError("Не задан OWNER_ID. Укажите числовой Telegram ID владельца.")
    try:
        owner_id = int(owner_raw)
    except ValueError as exc:
        raise ValueError("OWNER_ID должен быть целым числом.") from exc
    if owner_id <= 0:
        raise ValueError("OWNER_ID должен быть положительным числом.")

    port_raw = (os.getenv("PORT", "8080") or "8080").strip()
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise ValueError("PORT должен быть целым числом.") from exc
    if not 1 <= port <= 65535:
        raise ValueError("PORT должен быть в диапазоне 1..65535.")

    db_path = (os.getenv("DB_PATH") or "messages.db").strip() or "messages.db"
    turso_url_raw = (os.getenv("TURSO_DATABASE_URL") or "").strip()
    turso_token = (os.getenv("TURSO_AUTH_TOKEN") or "").strip()
    if turso_url_raw and not turso_token:
        raise ValueError(
            "Задан TURSO_DATABASE_URL, но не задан TURSO_AUTH_TOKEN. "
            "Добавьте токен базы Turso в переменные окружения."
        )
    if turso_token and not turso_url_raw:
        raise ValueError(
            "Задан TURSO_AUTH_TOKEN, но не задан TURSO_DATABASE_URL. "
            "Добавьте URL базы Turso (libsql://... или https://...)."
        )
    try:
        turso_url = normalize_turso_url(turso_url_raw)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc

    log_channel_raw = (os.getenv("LOG_CHANNEL_ID") or "").strip()
    log_channel_id: int | None = None
    if log_channel_raw:
        try:
            log_channel_id = int(log_channel_raw)
        except ValueError as exc:
            raise ValueError(
                "LOG_CHANNEL_ID должен быть целым числом (ID чата/канала, например -100...)."
            ) from exc
        if log_channel_id == 0:
            raise ValueError("LOG_CHANNEL_ID не может быть 0.")

    retention_raw = (
        os.getenv("MESSAGE_RETENTION_DAYS") or str(DEFAULT_MESSAGE_RETENTION_DAYS)
    ).strip()
    try:
        message_retention_days = int(retention_raw)
    except ValueError as exc:
        raise ValueError("MESSAGE_RETENTION_DAYS должен быть целым числом.") from exc
    if message_retention_days < 0:
        raise ValueError(
            "MESSAGE_RETENTION_DAYS не может быть отрицательным (0 — отключить очистку)."
        )

    return Settings(
        bot_token=bot_token,
        owner_id=owner_id,
        port=port,
        db_path=db_path,
        turso_database_url=turso_url,
        turso_auth_token=turso_token,
        log_channel_id=log_channel_id,
        message_retention_days=message_retention_days,
    )


def configure_logging() -> None:
    logging.basicConfig(
        level=(os.getenv("LOG_LEVEL") or "INFO").upper(),
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )
    # aiogram logs every handled update at INFO; keep the log readable.
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)


# ---------------------------------------------------------------------------
# Message parsing / formatting helpers
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class ParsedMessage:
    chat_id: int
    message_id: int
    sender_id: int
    sender_name: str
    msg_type: str
    text: str
    file_id: str | None
    business_connection_id: str | None
    is_owner: bool
    reply_to_message_id: int | None
    timestamp: int
    sender_username: str = ""
    chat_name: str = ""
    chat_username: str = ""


def _clean_username(value: Any) -> str:
    """Normalise a Telegram username: no ``@``, no spaces, max 64 chars."""
    return str(value or "").strip().lstrip("@").strip()[:64]


def extract_sender_username(message: Message) -> str:
    """Return the sender's username without ``@`` (empty when unavailable)."""
    user = getattr(message, "from_user", None)
    if user is not None:
        return _clean_username(getattr(user, "username", ""))
    sender_chat = getattr(message, "sender_chat", None)
    if sender_chat is not None:
        return _clean_username(getattr(sender_chat, "username", ""))
    return ""


def extract_chat_meta(message: Message) -> tuple[str, str]:
    """Return ``(display_name, username)`` for the peer chat of a message."""
    chat = getattr(message, "chat", None)
    if chat is None:
        return "", ""
    username = _clean_username(getattr(chat, "username", ""))
    title = str(getattr(chat, "title", None) or "").strip()
    first_name = str(getattr(chat, "first_name", None) or "").strip()
    last_name = str(getattr(chat, "last_name", None) or "").strip()
    full_name = f"{first_name} {last_name}".strip()
    name = (title or full_name or username or "").strip()
    return name[:128], username


def extract_content(message: Message) -> tuple[str, str | None, str]:
    """Return (msg_type, file_id, text_or_caption) for a Telegram message.

    GIFs (``animation``) are checked before ``document`` because Telegram
    fills both fields for an animation. For photos the largest size is used.
    """
    caption = message.caption if message.caption is not None else ""
    text = message.text if message.text is not None else caption

    if message.animation is not None:
        return "animation", message.animation.file_id, text
    if message.photo:
        largest = max(
            message.photo,
            key=lambda size: ((size.width or 0) * (size.height or 0), size.file_size or 0),
        )
        return "photo", largest.file_id, text
    if message.video is not None:
        return "video", message.video.file_id, text
    if message.video_note is not None:
        return "video_note", message.video_note.file_id, text
    if message.voice is not None:
        return "voice", message.voice.file_id, text
    if message.sticker is not None:
        return "sticker", message.sticker.file_id, text
    if message.document is not None:
        return "document", message.document.file_id, text

    if message.text is not None:
        return TEXT_TYPE, None, message.text
    if message.caption is not None:
        return OTHER_TYPE, None, message.caption
    return OTHER_TYPE, None, ""


def extract_sender(message: Message, owner_id: int) -> tuple[int, str, bool]:
    """Return (sender_id, sender_name, is_owner) for a business message."""
    user = message.from_user
    sender_chat = message.sender_chat

    if user is not None:
        sender_id = user.id
        name = (user.full_name or "").strip()
        if not name and user.username:
            name = f"@{user.username}"
        if not name:
            name = str(sender_id)
    elif sender_chat is not None:
        sender_id = sender_chat.id
        name = (
            getattr(sender_chat, "title", None)
            or getattr(sender_chat, "full_name", None)
            or str(sender_id)
        )
    else:
        sender_id = 0
        name = "Неизвестно"

    # sender_business_bot is present only on outgoing messages sent on behalf
    # of the connected business account, so those always belong to the owner.
    is_owner = (sender_id == owner_id) or (message.sender_business_bot is not None)
    return sender_id, name, is_owner


def parse_message(message: Message, owner_id: int) -> ParsedMessage:
    msg_type, file_id, text = extract_content(message)
    sender_id, sender_name, is_owner = extract_sender(message, owner_id)
    sender_username = extract_sender_username(message)
    chat_name, chat_username = extract_chat_meta(message)
    reply = message.reply_to_message
    return ParsedMessage(
        chat_id=message.chat.id,
        message_id=message.message_id,
        sender_id=sender_id,
        sender_name=sender_name,
        msg_type=msg_type,
        text=text,
        file_id=file_id,
        business_connection_id=message.business_connection_id,
        is_owner=is_owner,
        reply_to_message_id=reply.message_id if reply is not None else None,
        timestamp=int(time.time()),
        sender_username=sender_username,
        chat_name=chat_name,
        chat_username=chat_username,
    )


def escape_clip(text: str | None, max_len: int) -> str:
    """HTML-escape text and truncate it so the escaped result fits max_len."""
    raw = text or ""
    if max_len <= 0:
        return ""

    escaped = html.escape(raw, quote=False)
    if len(escaped) <= max_len:
        return escaped

    ellipsis = "…"
    budget = max_len - len(ellipsis)
    parts: list[str] = []
    used = 0
    for char in raw:
        piece = html.escape(char, quote=False)
        if used + len(piece) > budget:
            break
        parts.append(piece)
        used += len(piece)
    return "".join(parts) + ellipsis


def display_content(msg_type: str, text: str | None) -> str:
    """Human-readable content for edit/delete notifications."""
    content = text or ""
    if msg_type == TEXT_TYPE:
        return content if content.strip() else "(пустое сообщение)"

    label = MEDIA_LABELS.get(msg_type)
    if label:
        return f"[{label}] {content}" if content.strip() else f"[{label}]"

    return content if content.strip() else "[сообщение]"


def deletion_content(row: dict[str, Any]) -> str:
    msg_type = str(row.get("msg_type") or OTHER_TYPE)
    text = row.get("text")
    if msg_type == TEXT_TYPE:
        return text if isinstance(text, str) and text.strip() else "(пустой текст)"
    return display_content(msg_type, text if isinstance(text, str) else None)


def format_edit_notification(new: ParsedMessage, old: dict[str, Any] | None) -> str:
    if old is None:
        old_content = "(сообщение не найдено в базе)"
    else:
        old_content = display_content(str(old.get("msg_type") or OTHER_TYPE), old.get("text"))

    new_content = display_content(new.msg_type, new.text)
    name = escape_clip(new.sender_name, 100)

    return (
        "✏️ <b>Сообщение изменено</b>\n"
        f"👤 <b>{name}</b> · чат <code>{new.chat_id}</code>\n\n"
        "<blockquote>"
        f"Было: {escape_clip(old_content, 1600)}\n"
        f"Стало: {escape_clip(new_content, 1600)}"
        "</blockquote>"
    )


def build_deleted_text_messages(rows: Sequence[dict[str, Any]]) -> list[str]:
    """Build one or more HTML notifications for deleted text-like messages.

    Several deleted text messages are grouped into a single numbered list
    (split only if the Telegram 4096-character limit is exceeded).
    """
    if not rows:
        return []

    chat_id = rows[0].get("chat_id")
    name = escape_clip(str(rows[0].get("sender_name") or "Неизвестно"), 100)

    if len(rows) == 1:
        header = (
            "🗑 <b>Удалено сообщение</b>\n"
            f"👤 <b>{name}</b> · чат <code>{chat_id}</code>\n\n"
        )
        content = escape_clip(deletion_content(rows[0]), 3600)
        return [header + "<blockquote>" + content + "</blockquote>"]

    header = (
        f"🗑 <b>Удалены сообщения: {len(rows)}</b>\n"
        f"👤 <b>{name}</b> · чат <code>{chat_id}</code>\n\n"
    )

    body_limit = 3500  # header + <blockquote> tags + body must stay below 4096
    chunks: list[list[str]] = []
    current: list[str] = []
    current_len = 0

    for index, row in enumerate(rows, start=1):
        content = escape_clip(deletion_content(row), 1200)
        item = f"{index}. {content}"
        addition = len(item) + (1 if current else 0)  # +1 for the newline
        if current and current_len + addition > body_limit:
            chunks.append(current)
            current = []
            current_len = 0
            addition = len(item)
        current.append(item)
        current_len += addition

    if current:
        chunks.append(current)

    return [
        header + "<blockquote>" + "\n".join(chunk) + "</blockquote>"
        for chunk in chunks
    ]


def format_deleted_media_caption(row: dict[str, Any]) -> str:
    msg_type = str(row.get("msg_type") or "other")
    label = MEDIA_LABELS.get(msg_type, "Медиа")
    name = escape_clip(str(row.get("sender_name") or "Неизвестно"), 100)
    caption = (
        f"🗑 <b>Удалено: {label}</b>\n"
        f"👤 <b>{name}</b> · чат <code>{row.get('chat_id')}</code>"
    )
    text = row.get("text")
    if isinstance(text, str) and text.strip():
        caption += "\n\n💬 " + escape_clip(text, 550)
    return caption


def format_reply_media_caption(msg_type: str, sender_name: str, text: str | None) -> str:
    label = MEDIA_LABELS.get(msg_type, "Медиа")
    name = escape_clip(sender_name or "Неизвестно", 100)
    caption = (
        "↩️ <b>Медиа из сообщения, на которое вы ответили</b>\n"
        f"👤 <b>{name}</b> · {label}"
    )
    if text and text.strip():
        caption += "\n\n💬 " + escape_clip(text, 500)
    return caption


def format_msk(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, MSK).strftime("%d.%m.%Y %H:%M") + " (мск)"


def subscription_kind(
    user_id: int,
    paid_until: int,
    *,
    owner_id: int | None = None,
    now: int | None = None,
    lifetime: bool = False,
) -> str:
    """Classify a subscription as lifetime/active/admin/expired/inactive."""
    current = int(time.time()) if now is None else now
    if lifetime:
        return "lifetime"
    if paid_until > current:
        return "active"
    if owner_id is not None and user_id == owner_id:
        # The bot owner (admin) always has access.
        return "admin"
    if paid_until > 0:
        return "expired"
    return "inactive"


def format_subscription_line(
    user_id: int,
    paid_until: int,
    *,
    owner_id: int | None = None,
    now: int | None = None,
    lifetime: bool = False,
) -> str:
    kind = subscription_kind(
        user_id, paid_until, owner_id=owner_id, now=now, lifetime=lifetime
    )
    if kind == "lifetime":
        return "💎 Подписка активна навсегда"
    if kind == "active":
        return f"💎 Подписка активна до {format_msk(paid_until)}"
    if kind == "admin":
        return "💎 Подписка активна"
    if kind == "expired":
        return f"💎 Подписка истекла {format_msk(paid_until)}"
    return "💎 Подписка не активна"


def format_main_menu_status(
    user_id: int,
    paid_until: int,
    *,
    owner_id: int | None = None,
    now: int | None = None,
    lifetime: bool = False,
) -> str:
    kind = subscription_kind(
        user_id, paid_until, owner_id=owner_id, now=now, lifetime=lifetime
    )
    if kind == "lifetime":
        return "✅ Подписка активна навсегда"
    if kind == "active":
        return f"✅ Подписка активна до {format_msk(paid_until)}"
    if kind == "admin":
        return "✅ Подписка активна"
    if kind == "expired":
        return f"⏳ Подписка истекла {format_msk(paid_until)}"
    return "⏳ Подписка не активна"


def format_profile_status(
    user_id: int,
    paid_until: int,
    *,
    owner_id: int | None = None,
    now: int | None = None,
    lifetime: bool = False,
) -> str:
    kind = subscription_kind(
        user_id, paid_until, owner_id=owner_id, now=now, lifetime=lifetime
    )
    if kind == "lifetime":
        return "Активна навсегда"
    if kind == "active":
        return f"Активна до {format_msk(paid_until)}"
    if kind == "admin":
        return "Активна"
    if kind == "expired":
        return f"Истекла {format_msk(paid_until)}"
    return "Не активна"


def format_welcome(subscription_line: str | None = None) -> str:
    text = (
        "✅ <b>Бот подключён!</b>\n\n"
        "Теперь я сам пришлю сюда:\n"
        "🗑️ удалённые сообщения собеседника\n"
        "✏️ изменённые сообщения (что было и что стало)\n"
        "⏳ исчезающие фото, видео и голосовые, если ответить на них\n\n"
        "🔍 Проверьте: попросите друга написать вам и удалить сообщение.\n"
        "📂 Смотреть сохранённые переписки: «👤 Мой профиль» → «💬 Мои переписки»."
    )
    if subscription_line:
        text += "\n\n" + subscription_line
    return text


def format_main_menu(status_line: str, *, trial_days: int = 0) -> str:
    gift_line = ""
    if trial_days > 0:
        gift_line = (
            f"🎁 Вам активирован бесплатный доступ на <b>{trial_days} дней</b>!\n"
        )
    return (
        f"💎 <b>{BRAND_NAME}</b> — бот для защиты ваших чатов.\n\n"
        f"{gift_line}{status_line}\n\n"
        "Главное меню:"
    )


def format_payment_method_menu() -> str:
    return "💎 <b>Продление подписки</b>\n\nВыберите способ оплаты:"


def format_subscription_menu() -> str:
    return "⭐ Способ оплаты: Telegram Stars\n\nВыберите тариф:"


def format_subscription_required() -> str:
    return (
        "⏳ <b>Подписка не активна</b>\n\n"
        "Уведомления об удалённых и изменённых сообщениях и пересылка исчезающих медиа "
        "доступны по подписке.\n\n"
        "Нажмите «💎 Продлить подписку», чтобы выбрать способ оплаты и тариф."
    )


def format_free_days(referral_link: str | None = None) -> str:
    text = (
        "🔥 <b>Бесплатные дни</b>\n\n"
        "👥 Пригласите друга: +1 день за каждого, кто впервые запустит бота "
        "по вашей ссылке."
    )
    if referral_link:
        text += f"\n\n🔗 Ваша ссылка:\n<code>{html.escape(referral_link)}</code>"
    return text


def format_media_info() -> str:
    return (
        "♾ <b>Исчезающие медиа</b>\n\n"
        "Чтобы сохранить исчезающее фото, видео или голосовое — ответьте на него любым "
        "сообщением, бот пришлёт файл в личные сообщения.\n\n"
        "⚠️ <b>Отвечайте до того, как откроете фото, видео или голосовое.</b> "
        "После просмотра оно исчезает, и бот уже не сможет прислать вам его."
    )


def format_support(owner_id: int) -> str:
    return (
        "🆘 <b>Поддержка</b>\n\n"
        "Если у вас вопрос по работе бота или оплате — напишите владельцу бота: "
        f"<a href=\"tg://user?id={owner_id}\">открыть чат</a> "
        f"(ID <code>{owner_id}</code>).\n\n"
        "⚠️ Поддержка Telegram не помогает с платежами внутри бота."
    )


def format_terms() -> str:
    return (
        "📜 <b>Условия использования</b>\n\n"
        "Бот сохраняет сообщения Telegram Business в базе, чтобы присылать владельцу "
        "уведомления об удалённых и изменённых сообщениях и исчезающих медиа.\n\n"
        "Подписка — цифровая услуга. Оплата проходит в Telegram Stars. "
        "Возврат средств — по запросу через поддержку; возврат выполняется в Stars.\n\n"
        "Продолжая пользоваться ботом, вы соглашаетесь с этими условиями."
    )


def format_profile(
    user_id: int,
    subscription_status: str,
    *,
    saved_messages: int,
    saved_media: int,
) -> str:
    return (
        "👤 <b>Личный кабинет</b>\n\n"
        f"Учетный номер: <code>{user_id}</code>\n"
        f"Подписка: {subscription_status}\n\n"
        "📊 <b>Статистика:</b>\n"
        f"Спасенных сообщений: {saved_messages}\n"
        f"Сохраненных медиа: {saved_media}"
    )


def format_profile_promo_prompt() -> str:
    return (
        "🎟 <b>Промокод</b>\n\n"
        "Отправьте промокод одним сообщением.\n"
        "Для отмены: /cancel"
    )


def format_profile_wipe_confirm() -> str:
    return (
        "🗑 <b>Удалить переписки</b>\n\n"
        "Будут удалены все сохранённые сообщения и медиа в ваших чатах. "
        "Подписка останется активной.\n\n"
        "Вы уверены?"
    )


def format_profile_wipe_done(count: int) -> str:
    return f"✅ <b>Переписки удалены</b>\n\nУдалено сообщений: {count}."


def build_main_keyboard(*, is_admin: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="💎 Продлить подписку", callback_data="sub:menu")],
        [InlineKeyboardButton(text="🔥 Бесплатные дни", callback_data="free:menu")],
        [
            InlineKeyboardButton(text="👤 Мой профиль", callback_data="profile:menu"),
            InlineKeyboardButton(text="🆘 Поддержка", callback_data="support:menu"),
        ],
        [InlineKeyboardButton(text="♾ Исчезающие медиа", callback_data="media:info")],
    ]
    if is_admin:
        rows.append(
            [InlineKeyboardButton(text="🛠 Админ-панель", callback_data="adm:menu")]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_payment_method_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⭐ Telegram Stars", callback_data="sub:stars")],
            [InlineKeyboardButton(text="↩ Назад", callback_data="menu:main")],
        ]
    )


def build_subscription_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text=plan.button_text, callback_data=f"sub:buy:{plan.id}")]
        for plan in SUBSCRIPTION_PLANS.values()
    ]
    rows.append([InlineKeyboardButton(text="↩ Назад", callback_data="sub:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_back_keyboard(callback_data: str = "menu:main") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="↩ Назад", callback_data=callback_data)]]
    )


def build_profile_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📨 Использовать промокод", callback_data="profile:promo")],
            [InlineKeyboardButton(text="💬 Мои переписки", callback_data="profile:chats")],
            [InlineKeyboardButton(text="🗑 Удалить переписки", callback_data="profile:wipe")],
            [InlineKeyboardButton(text="↩ Назад", callback_data="menu:main")],
        ]
    )


def build_profile_wipe_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="✅ Да, удалить", callback_data="profile:wipe_confirm")],
            [InlineKeyboardButton(text="↩ Назад", callback_data="profile:menu")],
        ]
    )


def build_referral_link(bot_username: str | None, user_id: int) -> str | None:
    username = (bot_username or "").strip().lstrip("@")
    if not username:
        return None
    return f"https://t.me/{username}?start=ref_{user_id}"


def build_referral_share_url(referral_link: str) -> str:
    share_text = "Попробуй бота для защиты переписок!"
    return (
        "https://t.me/share/url?"
        f"url={quote(referral_link, safe='')}&text={quote(share_text, safe='')}"
    )


def build_free_days_keyboard(referral_link: str | None) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if referral_link:
        rows.append(
            [
                InlineKeyboardButton(
                    text="👥 Пригласить друга",
                    url=build_referral_share_url(referral_link),
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="↩ Назад", callback_data="menu:main")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_subscription_payload(payload: str | None) -> tuple[SubscriptionPlan, int] | None:
    """Parse ``sub:<plan_id>:<user_id>`` into a plan and payer id."""
    parts = (payload or "").split(":")
    if len(parts) != 3 or parts[0] != "sub":
        return None
    plan = SUBSCRIPTION_PLANS.get(parts[1])
    if plan is None:
        return None
    try:
        user_id = int(parts[2])
    except ValueError:
        return None
    return plan, user_id


def parse_telegram_user_id(raw: str | None) -> int | None:
    """Return a positive Telegram user ID from decimal digits, or ``None``."""
    value = (raw or "").strip()
    if not value or not value.isascii() or not value.isdigit():
        return None
    user_id = int(value)
    if not 1 <= user_id <= 2**63 - 1:
        return None
    return user_id


def normalize_promo_code(raw: str | None) -> str:
    return (raw or "").strip().upper()


def format_admin_grant_menu(user_id: int, subscription_line: str | None = None) -> str:
    text = (
        "🛠 <b>Выдача подписки</b>\n\n"
        f"👤 Пользователь: <code>{user_id}</code>"
    )
    if subscription_line:
        text += "\n" + subscription_line
    text += "\n\nВыберите срок подписки:"
    return text


def build_admin_grant_keyboard(user_id: int) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton(
                text=plan.button_text,
                callback_data=f"adm:plan:{user_id}:{plan.id}",
            )
        ]
        for plan in ADMIN_GRANT_PLANS.values()
    ]
    rows.append([InlineKeyboardButton(text="↩ Отмена", callback_data="adm:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_admin_grant_payload(payload: str | None) -> tuple[int, AdminGrantPlan] | None:
    """Parse ``adm:plan:<user_id>:<plan_id>`` into a target user and plan."""
    parts = (payload or "").split(":")
    if len(parts) != 4 or parts[0] != "adm" or parts[1] != "plan":
        return None
    user_id = parse_telegram_user_id(parts[2])
    plan = ADMIN_GRANT_PLANS.get(parts[3])
    if user_id is None or plan is None:
        return None
    return user_id, plan


ADMIN_DELETE_MODE_TITLES = {
    "reset": "сброс профиля (рефералы, подписка, платежи, промокоды)",
    "messages": "удаление переписок",
    "all": "полное удаление по ID",
}


def format_admin_panel() -> str:
    return (
        "🛠 <b>Админ-панель</b>\n\n"
        "Выберите действие:\n"
        "• 📊 <b>Статистика</b> — пользователи, подписки, платежи Stars\n"
        "• 👥 <b>Пользователи</b> — список и карточка пользователя\n"
        "• 🔍 <b>Поиск пользователя</b> — по ID, @username или имени\n"
        "• 💳 <b>Платежи</b> — последние оплаты и возвраты\n"
        "• 🎁 <b>Выдать подписку</b> — по Telegram ID\n"
        "• 📝 <b>Выдать свои дни</b> — ID и количество дней\n"
        "• 🗑 <b>Удалить из БД по ID</b> — сбросить профиль/переписки\n"
        "• 💾 <b>Бэкап БД</b> — скачать JSON-дамп (.json.gz)"
    )


def build_admin_panel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Статистика", callback_data="adm:stats"),
                InlineKeyboardButton(text="👥 Пользователи", callback_data="adm:users"),
            ],
            [
                InlineKeyboardButton(text="🔍 Поиск", callback_data="adm:search"),
                InlineKeyboardButton(text="💳 Платежи", callback_data="adm:payments"),
            ],
            [InlineKeyboardButton(text="🎁 Выдать подписку", callback_data="adm:grant")],
            [InlineKeyboardButton(text="📝 Выдать свои дни", callback_data="adm:days")],
            [InlineKeyboardButton(text="🗑 Удалить из БД по ID", callback_data="adm:delete")],
            [InlineKeyboardButton(text="💾 Бэкап БД", callback_data="adm:backup")],
            [InlineKeyboardButton(text="↩ Назад", callback_data="menu:main")],
        ]
    )


def format_admin_delete_prompt() -> str:
    return (
        "🗑 <b>Удаление из БД по ID</b>\n\n"
        "Отправьте Telegram ID пользователя (только цифры).\n"
        "Например: <code>123456789</code>\n\n"
        "Для отмены: /cancel"
    )


def format_admin_user_info(
    user_id: int,
    info: dict[str, Any],
    *,
    owner_id: int | None = None,
) -> str:
    user = info.get("user")
    subscription = info.get("subscription")
    lines = [
        "🗑 <b>Удаление из БД по ID</b>",
        "",
        f"👤 ID: <code>{user_id}</code>",
    ]
    if user is not None:
        lines.append("📝 Запись в users: <b>есть</b>")
        first_seen = int(user.get("first_seen_at") or 0)
        if first_seen:
            lines.append(f"🕒 Первый запуск: {format_msk(first_seen)}")
        referrer_id = user.get("referrer_id")
        if referrer_id:
            lines.append(f"🔗 Пришёл по ссылке: <code>{int(referrer_id)}</code>")
        else:
            lines.append("🔗 Пришёл по ссылке: —")
    else:
        lines.append("📝 Запись в users: <b>нет</b>")
    lines.append(f"👥 Пригласил пользователей: {int(info.get('referrals_count') or 0)}")

    if subscription is not None:
        sub_line = format_subscription_line(
            user_id,
            int(subscription.get("paid_until") or 0),
            owner_id=owner_id,
            lifetime=bool(subscription.get("lifetime")),
        )
    else:
        sub_line = format_subscription_line(user_id, 0, owner_id=owner_id)
    lines.append(sub_line)
    lines.append(
        f"💳 Платежей: {int(info.get('payments_count') or 0)} "
        f"({int(info.get('payments_stars') or 0)} ⭐)"
    )
    lines.append(f"🎟 Промокодов использовано: {int(info.get('promo_redemptions') or 0)}")
    lines.append(
        f"🔌 Подключений: {int(info.get('connections_count') or 0)} · "
        f"💬 Сообщений: {int(info.get('messages_count') or 0)}"
    )
    lines.extend(
        [
            "",
            "<b>Что удалить:</b>",
            "🧹 <b>Сбросить профиль</b> — users, подписка, платежи и промокоды. "
            "Переписки и подключения останутся.",
            "🗑 <b>Удалить переписки</b> — только сохранённые сообщения этого ID.",
            "💥 <b>Удалить всё</b> — профиль, подписка, платежи, промокоды, "
            "подключения и переписки.",
        ]
    )
    return "\n".join(lines)


def build_admin_user_keyboard(user_id: int, info: dict[str, Any]) -> InlineKeyboardMarkup:
    messages_count = int(info.get("messages_count") or 0)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(
                text="🧹 Сбросить профиль",
                callback_data=f"adm:del_exe:reset:{user_id}",
            )],
            [InlineKeyboardButton(
                text=f"🗑 Удалить переписки ({messages_count})",
                callback_data=f"adm:del_exe:messages:{user_id}",
            )],
            [InlineKeyboardButton(
                text="💥 Удалить всё по ID",
                callback_data=f"adm:del_exe:all:{user_id}",
            )],
            [InlineKeyboardButton(text="↩ Назад", callback_data="adm:menu")],
        ]
    )


def parse_admin_delete_payload(payload: str | None) -> tuple[str, int] | None:
    """Parse ``adm:del_exe:<mode>:<user_id>`` into a mode and target user."""
    parts = (payload or "").split(":")
    if len(parts) != 4 or parts[0] != "adm" or parts[1] != "del_exe":
        return None
    mode = parts[2]
    if mode not in ADMIN_DELETE_MODE_TITLES:
        return None
    user_id = parse_telegram_user_id(parts[3])
    if user_id is None:
        return None
    return mode, user_id


def format_admin_delete_result(user_id: int, mode: str, counts: dict[str, int]) -> str:
    title = ADMIN_DELETE_MODE_TITLES.get(mode, mode)
    lines = [
        "✅ <b>Удаление выполнено</b>",
        "",
        f"👤 ID: <code>{user_id}</code>",
        f"Режим: <b>{html.escape(title)}</b>",
        "",
    ]
    if mode in {"reset", "all"}:
        lines.append(
            "🧹 Запись users: "
            + ("удалена" if counts.get("users") else "не найдена")
        )
        lines.append(f"💎 Подписка: удалено записей {counts.get('subscriptions', 0)}")
        lines.append(f"💳 Платежи: удалено записей {counts.get('payments', 0)}")
        lines.append(
            f"🎟 Промокоды: удалено активаций {counts.get('promo_redemptions', 0)}"
        )
    if mode in {"messages", "all"}:
        lines.append(f"💬 Переписки: удалено сообщений {counts.get('messages', 0)}")
    if mode == "all":
        lines.append(
            f"🔌 Подключения: удалено записей {counts.get('connections', 0)}"
        )
    return "\n".join(lines)


def build_admin_delete_result_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Удалить ещё по ID", callback_data="adm:delete")],
            [
                InlineKeyboardButton(text="🛠 В админ-панель", callback_data="adm:menu"),
                InlineKeyboardButton(text="↩ В меню", callback_data="menu:main"),
            ],
        ]
    )


def parse_owner_chats_page(payload: str | None) -> int | None:
    """Parse ``profile:chats`` or ``profile:chats:<page>`` into a page number."""
    parts = (payload or "").split(":")
    if len(parts) == 2 and parts[0] == "profile" and parts[1] == "chats":
        return 0
    if len(parts) == 3 and parts[0] == "profile" and parts[1] == "chats":
        if parts[2].isascii() and parts[2].isdigit():
            return int(parts[2])
    return None


def parse_owner_chat_payload(payload: str | None) -> tuple[int, int] | None:
    """Parse ``profile:chat:<chat_id>:<page>`` into a chat ID and page."""
    parts = (payload or "").split(":")
    if len(parts) != 4 or parts[0] != "profile" or parts[1] != "chat":
        return None
    try:
        chat_id = int(parts[2])
    except ValueError:
        return None
    if not (parts[3].isascii() and parts[3].isdigit()):
        return None
    return chat_id, int(parts[3])


def format_msk_short(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, MSK).strftime("%d.%m.%y %H:%M")


def format_owner_chats_list(
    chats: Sequence[dict[str, Any]],
    *,
    total_chats: int,
    page: int,
    total_pages: int,
) -> str:
    if not chats:
        return (
            "💬 <b>Сохранённые переписки</b>\n\n"
            "У вас пока нет сохранённых переписок.\n"
            "Они появятся здесь, как только бот получит сообщения из подключённого Telegram Business."
        )
    lines = [
        "💬 <b>Сохранённые переписки</b>",
        "",
        f"Всего чатов: <b>{total_chats}</b> · страница {page + 1}/{total_pages}",
        "Выберите чат, чтобы посмотреть сообщения:",
        "",
    ]
    start = page * OWNER_CHATS_PAGE_SIZE
    for index, chat in enumerate(chats, start=start + 1):
        chat_id = int(chat["chat_id"])
        peer_name = str(chat.get("peer_name") or "").strip()
        title = escape_clip(peer_name, 80) if peer_name else "Чат"
        lines.append(
            f"{index}. <b>{title}</b> · <code>{chat_id}</code>\n"
            f"   💬 {int(chat.get('message_count') or 0)} сообщ. · "
            f"{format_msk_short(int(chat.get('last_at') or 0))}"
        )
    return "\n".join(lines)


def build_owner_chats_keyboard(
    chats: Sequence[dict[str, Any]],
    *,
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for chat in chats:
        chat_id = int(chat["chat_id"])
        peer_name = str(chat.get("peer_name") or "").strip() or f"Чат {chat_id}"
        label = escape_clip(peer_name, 24)
        count = int(chat.get("message_count") or 0)
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"💬 {label} · {count}",
                    callback_data=f"profile:chat:{chat_id}:0",
                )
            ]
        )
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton(
                    text="⬅ Назад",
                    callback_data=f"profile:chats:{page - 1}",
                )
            )
        if page + 1 < total_pages:
            nav.append(
                InlineKeyboardButton(
                    text="Вперёд ➡",
                    callback_data=f"profile:chats:{page + 1}",
                )
            )
        if nav:
            rows.append(nav)
    rows.append([InlineKeyboardButton(text="↩ Назад", callback_data="profile:menu")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_owner_chat_messages(
    chat_id: int,
    *,
    peer_name: str | None,
    rows: Sequence[dict[str, Any]],
    total: int,
    page: int,
    total_pages: int,
    owner_id: int,
) -> str:
    title = (
        f"<b>{escape_clip(peer_name, 80)}</b>"
        if peer_name and peer_name.strip()
        else f"<b>Чат <code>{chat_id}</code></b>"
    )
    lines = [
        f"💬 {title}",
        f"<code>{chat_id}</code> · всего сообщений: <b>{total}</b> · "
        f"страница {page + 1}/{total_pages}",
        "",
    ]
    if not rows:
        lines.append("В этом чате пока нет сохранённых сообщений.")
        return "\n".join(lines)
    start = page * OWNER_CHAT_MESSAGES_PAGE_SIZE
    for index, row in enumerate(rows, start=start + 1):
        sender_id = int(row.get("sender_id") or 0)
        is_owner = bool(row.get("is_owner")) or sender_id == owner_id
        if is_owner:
            who = "Вы"
        else:
            who = escape_clip(str(row.get("sender_name") or "Собеседник"), 60)
        when = format_msk_short(int(row.get("created_at") or 0))
        deleted_mark = " · 🗑 удалено" if row.get("is_deleted") else ""
        content = display_content(
            str(row.get("msg_type") or OTHER_TYPE),
            row.get("text") if isinstance(row.get("text"), str) else None,
        )
        lines.append(
            f"{index}. <b>{who}</b> · {when}{deleted_mark}\n"
            f"{escape_clip(content, 260)}"
        )
    return "\n".join(lines)


def build_owner_chat_keyboard(
    chat_id: int,
    *,
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text="⬅ Новее",
                callback_data=f"profile:chat:{chat_id}:{page - 1}",
            )
        )
    if page + 1 < total_pages:
        nav.append(
            InlineKeyboardButton(
                text="Старее ➡",
                callback_data=f"profile:chat:{chat_id}:{page + 1}",
            )
        )
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="↩ К списку чатов", callback_data="profile:chats:0")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# ---------------------------------------------------------------------------
# Admin panel: stats, users, payments, user card, backup
# ---------------------------------------------------------------------------


def format_subscription_expiring(
    user_id: int, paid_until: int, *, now: int
) -> str:
    remaining = max(0, int(paid_until) - int(now))
    hours = max(1, (remaining + 3599) // 3600)
    return (
        "⏳ <b>Подписка скоро закончится</b>\n\n"
        f"Доступ к {BRAND_NAME} активен до <b>{format_msk(paid_until)}</b> "
        f"(осталось около {hours} ч.).\n\n"
        "Продлите подписку заранее, чтобы уведомления об удалённых и изменённых "
        "сообщениях не прервались."
    )


def _caption_body_limit(header: str, *, max_caption: int = 1000) -> int:
    """How many escaped body characters still fit into a media caption."""
    return max(80, max_caption - len(header) - 2)


def neutralize_mentions(text: str | None) -> str:
    """Break ``@username`` mentions in copied bodies without visible changes.

    A zero-width space after ``@`` prevents Telegram from turning the text
    into a mention that could notify the peer when posted to the group.
    """
    return (text or "").replace("@", "@\u200b")


def format_profile_inline(
    user_id: int,
    *,
    username: str = "",
    full_name: str = "",
    fallback_name: str = "",
    name_limit: int = 40,
) -> str:
    """Format a compact HTML profile line without triggering mentions.

    Example: ``Иван Петров · <code>@ivan</code> · <code>222</code>``.
    The username is wrapped in ``<code>`` so Telegram does not create a
    clickable mention/link to the user.
    """
    username = _clean_username(username)
    full_name = str(full_name or "").strip()
    fallback_name = str(fallback_name or "").strip()
    if username and full_name.lstrip("@") == username:
        full_name = ""
    if username and fallback_name.lstrip("@") == username:
        fallback_name = ""
    name = full_name or fallback_name
    parts: list[str] = []
    if name:
        parts.append(escape_clip(name, name_limit))
    if username:
        parts.append(f"<code>@{escape_clip(username, 64)}</code>")
    if user_id:
        parts.append(f"<code>{int(user_id)}</code>")
    return " · ".join(parts) if parts else "—"


def parsed_from_row(row: dict[str, Any], owner_id: int) -> ParsedMessage:
    """Rebuild a :class:`ParsedMessage` from a stored ``messages`` row."""
    sender_id = int(row.get("sender_id") or 0)
    is_owner = bool(row.get("is_owner")) or (
        bool(sender_id) and sender_id == int(owner_id)
    )
    timestamp = int(row.get("created_at") or row.get("updated_at") or 0)
    return ParsedMessage(
        chat_id=int(row.get("chat_id") or 0),
        message_id=int(row.get("message_id") or 0),
        sender_id=sender_id,
        sender_name=str(row.get("sender_name") or ""),
        msg_type=str(row.get("msg_type") or OTHER_TYPE),
        text=str(row.get("text") or ""),
        file_id=str(row["file_id"]) if row.get("file_id") else None,
        business_connection_id=(
            str(row["business_connection_id"])
            if row.get("business_connection_id")
            else None
        ),
        is_owner=is_owner,
        reply_to_message_id=(
            int(row["reply_to_message_id"])
            if row.get("reply_to_message_id") is not None
            else None
        ),
        timestamp=timestamp,
    )


def format_channel_message_header(
    record: ParsedMessage,
    owner_user: int,
    *,
    owner_profile: dict[str, Any] | None = None,
    peer_profile: dict[str, Any] | None = None,
) -> str:
    """Header attached to every business message copied to the log channel."""
    direction = (
        "📤 <b>Исходящее</b>"
        if record.is_owner
        else "📩 <b>Входящее</b>"
    )
    owner_p = owner_profile or {}
    peer_p = peer_profile or {}

    owner_username = _clean_username(owner_p.get("username")) or (
        record.sender_username if record.is_owner else ""
    )
    owner_full_name = str(owner_p.get("full_name") or "").strip()
    if not owner_full_name and record.is_owner and not record.sender_name.startswith("@"):
        owner_full_name = record.sender_name
    owner_line = format_profile_inline(
        owner_user,
        username=owner_username,
        full_name=owner_full_name,
        fallback_name=record.sender_name if record.is_owner else "",
        name_limit=40,
    )

    peer_username = _clean_username(peer_p.get("username")) or record.chat_username
    if not peer_username and not record.is_owner:
        peer_username = record.sender_username
    if peer_p.get("full_name"):
        peer_full_name = str(peer_p.get("full_name") or "").strip()
    elif record.is_owner:
        peer_full_name = record.chat_name
    elif record.sender_name and not record.sender_name.startswith("@"):
        peer_full_name = record.sender_name
    else:
        peer_full_name = record.chat_name
    peer_fallback = "" if record.is_owner else record.sender_name
    peer_line = format_profile_inline(
        record.chat_id,
        username=peer_username,
        full_name=peer_full_name,
        fallback_name=peer_fallback,
        name_limit=40,
    )

    sender_full_name = (
        record.sender_name
        if record.sender_name and not record.sender_name.startswith("@")
        else ""
    )
    sender_line = format_profile_inline(
        record.sender_id or record.chat_id,
        username=record.sender_username,
        full_name=sender_full_name,
        fallback_name=record.sender_name or "—",
        name_limit=40,
    )

    lines = [
        f"{direction} · {format_msk_short(record.timestamp)}",
        f"🔌 Владелец: {owner_line}",
        f"👥 Собеседник: {peer_line}",
        f"✍️ Написал: {sender_line}",
        f"💬 Чат: <code>{record.chat_id}</code> · сообщение <code>{record.message_id}</code>",
    ]
    if record.reply_to_message_id:
        lines.append(f"↪️ Ответ на: <code>{record.reply_to_message_id}</code>")
    return "\n".join(lines)


def format_saved_message_header(
    record: ParsedMessage,
    owner_user: int,
    *,
    owner_profile: dict[str, Any] | None = None,
    peer_profile: dict[str, Any] | None = None,
) -> str:
    """Header for a saved message copied from the viewer into the group."""
    base = format_channel_message_header(
        record,
        owner_user,
        owner_profile=owner_profile,
        peer_profile=peer_profile,
    )
    return "📋 <b>Из сохранённых сообщений</b>\n" + base


def parse_log_list_payload(payload: str | None) -> int | None:
    """Parse ``lc:l:<page>`` into a page number."""
    parts = (payload or "").split(":")
    if len(parts) == 3 and parts[0] == "lc" and parts[1] == "l":
        if parts[2].isascii() and parts[2].isdigit():
            return int(parts[2])
    return None


def _parse_signed_int_part(value: str) -> int | None:
    text = (value or "").strip()
    if not text:
        return None
    digits = text[1:] if text[0] == "-" else text
    if not digits or not digits.isascii() or not digits.isdigit():
        return None
    return int(text)


def parse_log_open_payload(payload: str | None) -> tuple[int, int] | None:
    """Parse ``lc:o:<owner_id>:<chat_id>`` into owner and chat IDs."""
    parts = (payload or "").split(":")
    if len(parts) != 4 or parts[0] != "lc" or parts[1] != "o":
        return None
    owner_id = _parse_signed_int_part(parts[2])
    chat_id = _parse_signed_int_part(parts[3])
    if owner_id is None or chat_id is None:
        return None
    return owner_id, chat_id


def parse_log_view_payload(payload: str | None) -> tuple[int, int, int] | None:
    """Parse ``lc:v:<owner_id>:<chat_id>:<page>``."""
    parts = (payload or "").split(":")
    if len(parts) != 5 or parts[0] != "lc" or parts[1] != "v":
        return None
    owner_id = _parse_signed_int_part(parts[2])
    chat_id = _parse_signed_int_part(parts[3])
    if owner_id is None or chat_id is None:
        return None
    if not (parts[4].isascii() and parts[4].isdigit()):
        return None
    return owner_id, chat_id, int(parts[4])


def parse_log_copy_payload(
    payload: str | None,
) -> tuple[int, int, int, int] | None:
    """Parse ``lc:c:<owner_id>:<chat_id>:<message_id>:<page>``."""
    parts = (payload or "").split(":")
    if len(parts) != 6 or parts[0] != "lc" or parts[1] != "c":
        return None
    owner_id = _parse_signed_int_part(parts[2])
    chat_id = _parse_signed_int_part(parts[3])
    message_id = _parse_signed_int_part(parts[4])
    if owner_id is None or chat_id is None or message_id is None:
        return None
    if not (parts[5].isascii() and parts[5].isdigit()):
        return None
    return owner_id, chat_id, message_id, int(parts[5])


def build_log_record_keyboard(
    owner_id: int, chat_id: int
) -> InlineKeyboardMarkup:
    """Buttons attached to every log-channel post and copied message."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💬 Переписка",
                    callback_data=f"lc:o:{int(owner_id)}:{int(chat_id)}",
                ),
                InlineKeyboardButton(
                    text="🗂 Все чаты",
                    callback_data="lc:l:0",
                ),
            ]
        ]
    )


def _log_chat_button_label(chat: dict[str, Any]) -> str:
    peer_name = str(chat.get("peer_name") or "").strip()
    peer_username = str(chat.get("peer_username") or "").strip()
    if not peer_name and peer_username:
        peer_name = f"@{peer_username}"
    if not peer_name:
        peer_name = f"Чат {int(chat.get('chat_id') or 0)}"
    count = int(chat.get("message_count") or 0)
    label = f"💬 {peer_name} · {count}"
    return label if len(label) <= 64 else label[:63] + "…"


def format_log_chats_list(
    chats: Sequence[dict[str, Any]],
    *,
    total_chats: int,
    page: int,
    total_pages: int,
) -> str:
    if not chats:
        return (
            "🗂 <b>Все переписки</b>\n\n"
            "Сохранённых переписок пока нет.\n"
            "Они появятся здесь, как только бот получит сообщения из подключённого Telegram Business."
        )
    lines = [
        "🗂 <b>Все переписки</b>",
        "",
        f"Всего чатов: <b>{total_chats}</b> · страница {page + 1}/{total_pages}",
        "Нажмите на чат, чтобы открыть переписку и скопировать сообщение:",
        "",
    ]
    start = page * LOG_CHATS_PAGE_SIZE
    for index, chat in enumerate(chats, start=start + 1):
        owner_id = int(chat.get("owner_id") or 0)
        chat_id = int(chat["chat_id"])
        owner_line = format_profile_inline(
            owner_id,
            username=str(chat.get("owner_username") or ""),
            full_name=str(chat.get("owner_name") or ""),
            name_limit=32,
        )
        peer_line = format_profile_inline(
            chat_id,
            username=str(chat.get("peer_username") or ""),
            full_name=str(chat.get("peer_name") or ""),
            fallback_name="Собеседник",
            name_limit=32,
        )
        lines.append(
            f"{index}. 👥 {peer_line}\n"
            f"   🔌 Владелец: {owner_line}\n"
            f"   💬 {int(chat.get('message_count') or 0)} сообщ. · "
            f"{format_msk_short(int(chat.get('last_at') or 0))}"
        )
    return "\n".join(lines)


def build_log_chats_keyboard(
    chats: Sequence[dict[str, Any]],
    *,
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for chat in chats:
        owner_id = int(chat.get("owner_id") or 0)
        chat_id = int(chat["chat_id"])
        rows.append(
            [
                InlineKeyboardButton(
                    text=_log_chat_button_label(chat),
                    callback_data=f"lc:o:{owner_id}:{chat_id}",
                )
            ]
        )
    if total_pages > 1:
        nav: list[InlineKeyboardButton] = []
        if page > 0:
            nav.append(
                InlineKeyboardButton(
                    text="⬅ Назад",
                    callback_data=f"lc:l:{page - 1}",
                )
            )
        if page + 1 < total_pages:
            nav.append(
                InlineKeyboardButton(
                    text="Вперёд ➡",
                    callback_data=f"lc:l:{page + 1}",
                )
            )
        if nav:
            rows.append(nav)
    rows.append([InlineKeyboardButton(text="✖ Закрыть", callback_data="lc:close")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_log_chat_viewer(
    owner_id: int,
    chat_id: int,
    *,
    owner_profile: dict[str, Any] | None,
    peer_profile: dict[str, Any] | None,
    peer_fallback_name: str,
    rows: Sequence[dict[str, Any]],
    total: int,
    page: int,
    total_pages: int,
) -> str:
    owner_p = owner_profile or {}
    peer_p = peer_profile or {}
    owner_line = format_profile_inline(
        owner_id,
        username=str(owner_p.get("username") or ""),
        full_name=str(owner_p.get("full_name") or ""),
        name_limit=40,
    )
    peer_line = format_profile_inline(
        chat_id,
        username=str(peer_p.get("username") or ""),
        full_name=str(peer_p.get("full_name") or ""),
        fallback_name=peer_fallback_name or "Собеседник",
        name_limit=40,
    )
    lines = [
        "💬 <b>Переписка</b>",
        f"🔌 Владелец: {owner_line}",
        f"👥 Собеседник: {peer_line}",
        f"💬 Чат: <code>{chat_id}</code> · сообщений: <b>{total}</b> · "
        f"страница {page + 1}/{total_pages}",
        "",
    ]
    if not rows:
        lines.append("В этом чате пока нет сохранённых сообщений.")
        return "\n".join(lines)
    start = page * LOG_CHAT_MESSAGES_PAGE_SIZE
    for index, row in enumerate(rows, start=start + 1):
        sender_id = int(row.get("sender_id") or 0)
        is_owner = bool(row.get("is_owner")) or sender_id == owner_id
        who = "🔌 Владелец" if is_owner else "👥 Собеседник"
        when = format_msk_short(int(row.get("created_at") or row.get("updated_at") or 0))
        deleted_mark = " · 🗑 удалено" if row.get("is_deleted") else ""
        msg_type = str(row.get("msg_type") or OTHER_TYPE)
        content = display_content(
            msg_type,
            row.get("text") if isinstance(row.get("text"), str) else None,
        )
        lines.append(
            f"{index}. <b>{who}</b> · {when}{deleted_mark}\n"
            f"{escape_clip(neutralize_mentions(content), 300)}"
        )
    lines.append("")
    lines.append(
        "Нажмите «📋 Скопировать №N», чтобы отправить сообщение в текущий чат "
        "без уведомления собеседника."
    )
    return "\n".join(lines)


def build_log_chat_viewer_keyboard(
    owner_id: int,
    chat_id: int,
    rows: Sequence[dict[str, Any]],
    *,
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    kb_rows: list[list[InlineKeyboardButton]] = []
    start = page * LOG_CHAT_MESSAGES_PAGE_SIZE
    for index, row in enumerate(rows, start=start + 1):
        message_id = int(row.get("message_id") or 0)
        kb_rows.append(
            [
                InlineKeyboardButton(
                    text=f"📋 Скопировать №{index}",
                    callback_data=(
                        f"lc:c:{int(owner_id)}:{int(chat_id)}:{message_id}:{page}"
                    ),
                )
            ]
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text="⬅ Новее",
                callback_data=f"lc:v:{int(owner_id)}:{int(chat_id)}:{page - 1}",
            )
        )
    if page + 1 < total_pages:
        nav.append(
            InlineKeyboardButton(
                text="Старее ➡",
                callback_data=f"lc:v:{int(owner_id)}:{int(chat_id)}:{page + 1}",
            )
        )
    if nav:
        kb_rows.append(nav)
    kb_rows.append(
        [
            InlineKeyboardButton(
                text="🗂 Все чаты",
                callback_data="lc:l:0",
            ),
            InlineKeyboardButton(text="✖ Закрыть", callback_data="lc:close"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=kb_rows)


def format_admin_stats(stats: dict[str, Any]) -> str:
    return "\n".join(
        [
            "📊 <b>Статистика бота</b>",
            "",
            "👥 <b>Пользователи</b>",
            f"Всего: <b>{int(stats.get('users_total', 0))}</b>",
            f"Сегодня: {int(stats.get('users_today', 0))} · "
            f"за 7 дней: {int(stats.get('users_week', 0))} · "
            f"за 30 дней: {int(stats.get('users_month', 0))}",
            f"Пришли по реферальным ссылкам: {int(stats.get('referrals_total', 0))}",
            "",
            "💎 <b>Подписки</b>",
            f"Активных: <b>{int(stats.get('subs_active', 0))}</b> "
            f"(навсегда: {int(stats.get('subs_lifetime', 0))})",
            f"Истекают в ближайшие 24 ч: {int(stats.get('subs_expiring', 0))}",
            "",
            "🔌 <b>Подключения</b>",
            f"Всего: {int(stats.get('connections_total', 0))} · "
            f"включённых: {int(stats.get('connections_enabled', 0))}",
            "",
            "💬 <b>Сообщения</b>",
            f"Всего сохранено: <b>{int(stats.get('messages_total', 0))}</b> · "
            f"медиа: {int(stats.get('messages_media', 0))} · "
            f"удалено собеседником: {int(stats.get('messages_deleted', 0))}",
            f"За сегодня: {int(stats.get('messages_today', 0))}",
            "",
            "⭐ <b>Платежи Stars</b>",
            f"Оплат: <b>{int(stats.get('payments_count', 0))}</b> на "
            f"<b>{int(stats.get('payments_stars', 0))}</b> ⭐",
            f"Покупателей: {int(stats.get('payments_buyers', 0))} · "
            f"возвратов: {int(stats.get('refunds_count', 0))} на "
            f"{int(stats.get('refunds_stars', 0))} ⭐",
            f"Сегодня: {int(stats.get('payments_today_count', 0))} на "
            f"{int(stats.get('payments_today_stars', 0))} ⭐",
            "",
            "🎟 <b>Промокоды</b>",
            f"Кодов: {int(stats.get('promo_codes_count', 0))} · "
            f"активаций: {int(stats.get('promo_redemptions_count', 0))}",
        ]
    )


def _user_display_name(row: dict[str, Any]) -> str:
    username = str(row.get("username") or "").strip()
    full_name = str(row.get("full_name") or "").strip()
    parts: list[str] = []
    if username:
        parts.append(f"@{escape_clip(username, 32)}")
    if full_name:
        parts.append(escape_clip(full_name, 40))
    return " · ".join(parts) if parts else "—"


def format_admin_users_list(
    rows: Sequence[dict[str, Any]],
    *,
    total: int,
    page: int,
    total_pages: int,
    owner_id: int | None = None,
) -> str:
    lines = [
        "👥 <b>Пользователи бота</b>",
        "",
        f"Всего: <b>{total}</b> · страница {page + 1}/{total_pages}",
        "",
    ]
    if not rows:
        lines.append("Пользователей пока нет.")
        return "\n".join(lines)
    start = page * ADMIN_USERS_PAGE_SIZE
    for index, row in enumerate(rows, start=start + 1):
        user_id = int(row["user_id"])
        sub_line = format_subscription_line(
            user_id,
            int(row.get("paid_until") or 0),
            owner_id=owner_id,
            lifetime=bool(row.get("lifetime")),
        )
        lines.append(
            f"{index}. <code>{user_id}</code> — {_user_display_name(row)}\n"
            f"   {sub_line} · с {format_msk_short(int(row.get('first_seen_at') or 0))}"
        )
    return "\n".join(lines)


def build_admin_users_keyboard(
    rows: Sequence[dict[str, Any]],
    *,
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    kb_rows: list[list[InlineKeyboardButton]] = []
    for row in rows:
        user_id = int(row["user_id"])
        username = str(row.get("username") or "").strip()
        full_name = str(row.get("full_name") or "").strip()
        label = username or full_name or f"ID {user_id}"
        if len(label) > 26:
            label = label[:25] + "…"
        kb_rows.append(
            [
                InlineKeyboardButton(
                    text=f"👤 {label} · {user_id}",
                    callback_data=f"adm:user:{user_id}",
                )
            ]
        )
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(text="⬅ Назад", callback_data=f"adm:users:{page - 1}")
        )
    if page + 1 < total_pages:
        nav.append(
            InlineKeyboardButton(
                text="Вперёд ➡", callback_data=f"adm:users:{page + 1}"
            )
        )
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton(text="↩ В админ-панель", callback_data="adm:menu")])
    return InlineKeyboardMarkup(inline_keyboard=kb_rows)


def format_admin_search_results(query: str, rows: Sequence[dict[str, Any]]) -> str:
    lines = [
        "🔍 <b>Поиск пользователей</b>",
        "",
        f"Запрос: <code>{escape_clip(query, 80)}</code>",
        f"Найдено: <b>{len(rows)}</b>",
        "",
    ]
    for row in rows:
        user_id = int(row["user_id"])
        lines.append(f"• <code>{user_id}</code> — {_user_display_name(row)}")
    return "\n".join(lines)


def build_admin_search_results_keyboard(
    rows: Sequence[dict[str, Any]],
) -> InlineKeyboardMarkup:
    kb_rows: list[list[InlineKeyboardButton]] = []
    for row in rows:
        user_id = int(row["user_id"])
        username = str(row.get("username") or "").strip()
        full_name = str(row.get("full_name") or "").strip()
        label = username or full_name or f"ID {user_id}"
        if len(label) > 26:
            label = label[:25] + "…"
        kb_rows.append(
            [
                InlineKeyboardButton(
                    text=f"👤 {label} · {user_id}",
                    callback_data=f"adm:user:{user_id}",
                )
            ]
        )
    kb_rows.append([InlineKeyboardButton(text="↩ В админ-панель", callback_data="adm:menu")])
    return InlineKeyboardMarkup(inline_keyboard=kb_rows)


def format_admin_user_card(
    user_id: int,
    info: dict[str, Any],
    *,
    owner_id: int | None = None,
) -> str:
    user = info.get("user")
    subscription = info.get("subscription")
    lines = [
        "👤 <b>Карточка пользователя</b>",
        "",
        f"ID: <code>{user_id}</code>",
    ]
    if user is not None:
        username = str(user.get("username") or "").strip()
        full_name = str(user.get("full_name") or "").strip()
        lines.append(f"Ник: {'@' + escape_clip(username, 60) if username else '—'}")
        lines.append(f"Имя: {escape_clip(full_name, 80) if full_name else '—'}")
        first_seen = int(user.get("first_seen_at") or 0)
        if first_seen:
            lines.append(f"Первый запуск: {format_msk(first_seen)}")
        referrer_id = user.get("referrer_id")
        lines.append(
            f"Пришёл по реферальной ссылке: "
            f"{f'<code>{int(referrer_id)}</code>' if referrer_id else '—'}"
        )
    else:
        lines.append("Запись в users: <b>нет</b>")
    lines.append(f"Пригласил пользователей: {int(info.get('referrals_count') or 0)}")

    if subscription is not None:
        sub_line = format_subscription_line(
            user_id,
            int(subscription.get("paid_until") or 0),
            owner_id=owner_id,
            lifetime=bool(subscription.get("lifetime")),
        )
    else:
        sub_line = format_subscription_line(user_id, 0, owner_id=owner_id)
    lines.append(sub_line)
    lines.append(
        f"Платежей: {int(info.get('payments_count') or 0)} "
        f"({int(info.get('payments_stars') or 0)} ⭐)"
    )
    lines.append(f"Промокодов использовано: {int(info.get('promo_redemptions') or 0)}")
    lines.append(
        f"Подключений: {int(info.get('connections_count') or 0)} · "
        f"Сообщений: {int(info.get('messages_count') or 0)}"
    )
    return "\n".join(lines)


def build_admin_user_card_keyboard(
    user_id: int, info: dict[str, Any]
) -> InlineKeyboardMarkup:
    messages_count = int(info.get("messages_count") or 0)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎁 Выдать подписку",
                    callback_data=f"adm:grant_user:{user_id}",
                ),
                InlineKeyboardButton(
                    text="📝 Выдать дни",
                    callback_data=f"adm:days_user:{user_id}",
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🧹 Сбросить профиль",
                    callback_data=f"adm:del_exe:reset:{user_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text=f"🗑 Удалить переписки ({messages_count})",
                    callback_data=f"adm:del_exe:messages:{user_id}",
                )
            ],
            [
                InlineKeyboardButton(
                    text="💥 Удалить всё по ID",
                    callback_data=f"adm:del_exe:all:{user_id}",
                )
            ],
            [
                InlineKeyboardButton(text="👥 К списку", callback_data="adm:users:0"),
                InlineKeyboardButton(text="🛠 В админ-панель", callback_data="adm:menu"),
            ],
        ]
    )


def format_admin_payments_list(
    rows: Sequence[dict[str, Any]],
    *,
    total: int,
    page: int,
    total_pages: int,
    stats: dict[str, Any],
) -> str:
    lines = [
        "💳 <b>Платежи Stars</b>",
        "",
        f"Всего: <b>{total}</b> на <b>{int(stats.get('payments_stars', 0))}</b> ⭐ · "
        f"страница {page + 1}/{total_pages}",
        f"Возвратов: {int(stats.get('refunds_count', 0))} на "
        f"{int(stats.get('refunds_stars', 0))} ⭐",
        "",
    ]
    if not rows:
        lines.append("Платежей пока нет.")
        return "\n".join(lines)
    start = page * ADMIN_PAYMENTS_PAGE_SIZE
    for index, row in enumerate(rows, start=start + 1):
        user_id = int(row["user_id"])
        username = str(row.get("username") or "").strip()
        buyer = f"@{escape_clip(username, 32)}" if username else f"<code>{user_id}</code>"
        when = format_msk_short(int(row.get("created_at") or 0))
        status = (
            f"↩ возвращён {format_msk_short(int(row['refunded_at']))}"
            if row.get("refunded_at")
            else "✅ оплачен"
        )
        lines.append(
            f"{index}. {buyer} (<code>{user_id}</code>) · "
            f"<b>{int(row.get('stars') or 0)}</b> ⭐ · {escape_clip(str(row.get('plan_id') or ''), 20)}\n"
            f"   {when} · {status} · <code>{escape_clip(str(row.get('charge_id') or ''), 80)}</code>"
        )
    lines.extend(["", "<i>Возврат: <code>/refund CHARGE_ID</code></i>"])
    return "\n".join(lines)


def build_admin_payments_keyboard(
    *, page: int, total_pages: int
) -> InlineKeyboardMarkup:
    kb_rows: list[list[InlineKeyboardButton]] = []
    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(
            InlineKeyboardButton(
                text="⬅ Назад", callback_data=f"adm:payments:{page - 1}"
            )
        )
    if page + 1 < total_pages:
        nav.append(
            InlineKeyboardButton(
                text="Вперёд ➡", callback_data=f"adm:payments:{page + 1}"
            )
        )
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton(text="↩ В админ-панель", callback_data="adm:menu")])
    return InlineKeyboardMarkup(inline_keyboard=kb_rows)


def parse_admin_users_page(payload: str | None) -> int | None:
    parts = (payload or "").split(":")
    if len(parts) == 2 and parts == ["adm", "users"]:
        return 0
    if len(parts) == 3 and parts[0] == "adm" and parts[1] == "users":
        if parts[2].isascii() and parts[2].isdigit():
            return int(parts[2])
    return None


def parse_admin_payments_page(payload: str | None) -> int | None:
    parts = (payload or "").split(":")
    if len(parts) == 2 and parts == ["adm", "payments"]:
        return 0
    if len(parts) == 3 and parts[0] == "adm" and parts[1] == "payments":
        if parts[2].isascii() and parts[2].isdigit():
            return int(parts[2])
    return None


def parse_admin_user_id(payload: str | None) -> int | None:
    """Parse ``adm:user:<id>`` into a Telegram user ID."""
    parts = (payload or "").split(":")
    if len(parts) != 3 or parts[0] != "adm" or parts[1] != "user":
        return None
    raw = parts[2]
    if not (raw.isascii() and raw.isdigit()):
        return None
    user_id = int(raw)
    return user_id if user_id > 0 else None


def parse_admin_user_action(payload: str | None, action: str) -> int | None:
    """Parse ``adm:<action>:<user_id>`` for admin card actions."""
    parts = (payload or "").split(":")
    if len(parts) != 3 or parts[0] != "adm" or parts[1] != action:
        return None
    raw = parts[2]
    if not (raw.isascii() and raw.isdigit()):
        return None
    user_id = int(raw)
    return user_id if user_id > 0 else None


# ---------------------------------------------------------------------------
# SQLite storage
# ---------------------------------------------------------------------------


SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    sender_id INTEGER,
    sender_name TEXT NOT NULL DEFAULT '',
    msg_type TEXT NOT NULL,
    text TEXT,
    file_id TEXT,
    business_connection_id TEXT,
    is_owner INTEGER NOT NULL DEFAULT 0,
    reply_to_message_id INTEGER,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    deleted_at INTEGER,
    PRIMARY KEY (chat_id, message_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_sender_id ON messages(sender_id);
CREATE INDEX IF NOT EXISTS idx_messages_is_deleted ON messages(is_deleted);

CREATE TABLE IF NOT EXISTS business_connections (
    connection_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    user_chat_id INTEGER,
    is_enabled INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS subscriptions (
    user_id INTEGER PRIMARY KEY,
    paid_until INTEGER NOT NULL DEFAULT 0,
    lifetime INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    expiry_notified_for INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS payments (
    charge_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    plan_id TEXT NOT NULL,
    stars INTEGER NOT NULL,
    days INTEGER NOT NULL,
    paid_until INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    refunded_at INTEGER
);

CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    first_seen_at INTEGER NOT NULL,
    referrer_id INTEGER,
    username TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS promo_codes (
    code TEXT PRIMARY KEY,
    days INTEGER NOT NULL DEFAULT 0,
    lifetime INTEGER NOT NULL DEFAULT 0,
    max_uses INTEGER NOT NULL DEFAULT 0,
    uses INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS promo_redemptions (
    code TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    redeemed_at INTEGER NOT NULL,
    PRIMARY KEY (code, user_id)
);

CREATE TABLE IF NOT EXISTS profiles (
    user_id INTEGER PRIMARY KEY,
    username TEXT NOT NULL DEFAULT '',
    full_name TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL
);
"""


def _encode_turso_arg(value: Any) -> dict[str, Any]:
    """Encode a Python value for Turso's Hrana-over-HTTP JSON protocol."""
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        value = int(value)
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    if isinstance(value, float):
        return {"type": "float", "value": value}
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {
            "type": "blob",
            "base64": base64.b64encode(bytes(value)).decode("ascii"),
        }
    return {"type": "text", "value": str(value)}


def _decode_turso_value(value: Any) -> Any:
    """Decode one typed Hrana value from a Turso response."""
    if not isinstance(value, dict):
        return value
    value_type = value.get("type")
    if value_type == "null":
        return None
    if value_type == "integer":
        return int(value.get("value") or 0)
    if value_type == "float":
        raw = value.get("value")
        return float(raw) if raw is not None else None
    if value_type == "blob":
        return base64.b64decode(value.get("base64") or "")
    if value_type == "text":
        raw = value.get("value")
        return "" if raw is None else str(raw)
    return value.get("value")


def split_sql_statements(script: str) -> list[str]:
    """Split an SQL script into statements, respecting quoted literals."""
    statements: list[str] = []
    buf: list[str] = []
    quote_char: str | None = None
    index = 0
    length = len(script)
    while index < length:
        char = script[index]
        if quote_char is not None:
            buf.append(char)
            if char == quote_char:
                if index + 1 < length and script[index + 1] == quote_char:
                    buf.append(script[index + 1])
                    index += 2
                    continue
                quote_char = None
            index += 1
            continue
        if char in ("'", '"', "`"):
            quote_char = char
            buf.append(char)
        elif char == ";":
            statement = "".join(buf).strip()
            if statement:
                statements.append(statement)
            buf = []
        else:
            buf.append(char)
        index += 1
    statement = "".join(buf).strip()
    if statement:
        statements.append(statement)
    return statements


class TursoRow(dict):
    """Row that supports both ``row["column"]`` and ``row[0]`` access."""

    __slots__ = ("_values",)

    def __init__(self, columns: Sequence[str], values: Sequence[Any]) -> None:
        super().__init__(zip(columns, values))
        self._values = tuple(values)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return self._values[key]
        return super().__getitem__(key)


class TursoCursor:
    def __init__(self, rows: list[TursoRow], rowcount: int = 0) -> None:
        self._rows = rows
        self._index = 0
        self.rowcount = rowcount
        self.lastrowid = None

    async def fetchone(self) -> TursoRow | None:
        if self._index >= len(self._rows):
            return None
        row = self._rows[self._index]
        self._index += 1
        return row

    async def fetchall(self) -> list[TursoRow]:
        rows = self._rows[self._index :]
        self._index = len(self._rows)
        return rows

    async def close(self) -> None:
        return None


class TursoConnection:
    """Minimal aiosqlite-like connection over Turso SQL over HTTP (/v2/pipeline).

    Uses the existing aiohttp dependency, so there are no native wheels to
    build. Every statement is sent as a short-lived stream with ``close``.
    """

    RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

    def __init__(self, url: str, token: str, timeout: float = 30.0) -> None:
        self.url = normalize_turso_url(url)
        self.endpoint = f"{self.url}/v2/pipeline"
        self.token = token
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._session: aiohttp.ClientSession | None = None
        self._session_lock = asyncio.Lock()

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            async with self._session_lock:
                if self._session is None or self._session.closed:
                    self._session = aiohttp.ClientSession(
                        timeout=self._timeout,
                        headers={
                            "Authorization": f"Bearer {self.token}",
                            "Content-Type": "application/json",
                        },
                    )
        return self._session

    @staticmethod
    def _check_results(results: list[Any]) -> None:
        for result in results:
            if not isinstance(result, dict):
                raise RuntimeError("Turso вернул некорректный результат запроса")
            if result.get("type") == "error":
                error = result.get("error") or {}
                message = (
                    error.get("message") if isinstance(error, dict) else str(error)
                )
                raise RuntimeError(f"Ошибка Turso: {message or 'неизвестная ошибка'}")

    async def _pipeline(self, requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
        session = await self._get_session()
        payload = {"requests": requests}
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                async with session.post(self.endpoint, json=payload) as response:
                    text = await response.text()
                    if response.status in self.RETRY_STATUSES and attempt < 2:
                        last_error = RuntimeError(
                            f"Turso HTTP {response.status}: {text[:300]}"
                        )
                        await asyncio.sleep(0.5 * (attempt + 1))
                        continue
                    if response.status >= 400:
                        raise RuntimeError(
                            f"Turso HTTP {response.status}: {text[:500]}"
                        )
                    try:
                        data = json.loads(text)
                    except ValueError as exc:
                        raise RuntimeError(
                            f"Turso вернул некорректный JSON: {text[:200]}"
                        ) from exc
                    results = data.get("results")
                    if not isinstance(results, list):
                        raise RuntimeError("Turso вернул ответ без поля results")
                    return results
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = exc
                if attempt < 2:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"Нет связи с Turso: {exc}") from exc
        raise last_error or RuntimeError("Не удалось выполнить запрос к Turso")

    async def execute(
        self, sql: str, params: Sequence[Any] = ()
    ) -> TursoCursor:
        statement: dict[str, Any] = {"sql": sql}
        args = [_encode_turso_arg(value) for value in (params or ())]
        if args:
            statement["args"] = args
        results = await self._pipeline(
            [{"type": "execute", "stmt": statement}, {"type": "close"}]
        )
        self._check_results(results)
        first = results[0].get("response") or {}
        result = first.get("result") or {}
        columns = [
            str(column.get("name") or "")
            for column in (result.get("cols") or [])
            if isinstance(column, dict)
        ]
        rows = [
            TursoRow(
                columns,
                [_decode_turso_value(value) for value in (raw_row or [])],
            )
            for raw_row in (result.get("rows") or [])
        ]
        rowcount = int(result.get("affected_row_count") or 0)
        return TursoCursor(rows, rowcount=rowcount)

    async def executescript(self, script: str) -> None:
        statements = split_sql_statements(script)
        if not statements:
            return
        requests: list[dict[str, Any]] = [
            {"type": "execute", "stmt": {"sql": statement}}
            for statement in statements
        ]
        requests.append({"type": "close"})
        results = await self._pipeline(requests)
        self._check_results(results)

    async def commit(self) -> None:
        # Each Turso pipeline statement is committed automatically.
        return None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None


class Database:
    """SQLite-compatible storage: local aiosqlite or persistent Turso."""

    def __init__(
        self,
        path: str,
        *,
        turso_url: str | None = None,
        turso_token: str | None = None,
    ) -> None:
        self.path = path
        self.turso_url = normalize_turso_url(turso_url or "")
        self.turso_token = (turso_token or "").strip()
        if self.turso_url and not self.turso_token:
            raise ValueError("Для Turso не задан TURSO_AUTH_TOKEN")
        self._conn: Any = None
        self._delete_lock = asyncio.Lock()
        self._subscription_lock = asyncio.Lock()

    @property
    def is_remote(self) -> bool:
        return bool(self.turso_url)

    @property
    def label(self) -> str:
        if self.is_remote:
            return f"Turso ({self.turso_url})"
        return f"SQLite ({self.path})"

    @property
    def conn(self) -> Any:
        if self._conn is None:
            raise RuntimeError("База данных не подключена")
        return self._conn

    async def connect(self) -> None:
        if self._conn is not None:
            return

        if self.is_remote:
            connection = TursoConnection(self.turso_url, self.turso_token)
            try:
                cursor = await connection.execute("SELECT 1")
                await cursor.close()
                await connection.executescript(SCHEMA)
                self._conn = connection
                await self._migrate()
            except Exception:
                await connection.close()
                if self._conn is connection:
                    self._conn = None
                raise
            return

        if self.path != ":memory:":
            db_file = Path(self.path).expanduser().resolve()
            db_file.parent.mkdir(parents=True, exist_ok=True)

        self._conn = await aiosqlite.connect(self.path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA synchronous=NORMAL")
        await self._conn.execute("PRAGMA busy_timeout=5000")
        await self._conn.executescript(SCHEMA)
        await self._migrate()
        await self._conn.commit()

    async def _migrate(self) -> None:
        """Bring databases created by older versions up to the current schema."""
        cursor = await self._conn.execute("PRAGMA table_info(subscriptions)")
        columns = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        if "lifetime" not in columns:
            await self._conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN lifetime INTEGER NOT NULL DEFAULT 0"
            )
        if "expiry_notified_for" not in columns:
            await self._conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN expiry_notified_for INTEGER NOT NULL DEFAULT 0"
            )

        cursor = await self._conn.execute("PRAGMA table_info(payments)")
        payment_columns = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        if "refunded_at" not in payment_columns:
            await self._conn.execute(
                "ALTER TABLE payments ADD COLUMN refunded_at INTEGER"
            )

        cursor = await self._conn.execute("PRAGMA table_info(users)")
        user_columns = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        if "username" not in user_columns:
            await self._conn.execute(
                "ALTER TABLE users ADD COLUMN username TEXT NOT NULL DEFAULT ''"
            )
        if "full_name" not in user_columns:
            await self._conn.execute(
                "ALTER TABLE users ADD COLUMN full_name TEXT NOT NULL DEFAULT ''"
            )

        # Profiles created before the profiles table existed: seed them from
        # bot users once. INSERT OR IGNORE keeps fresher profile data intact.
        await self._conn.execute(
            """
            INSERT OR IGNORE INTO profiles (user_id, username, full_name, updated_at)
            SELECT user_id, username, full_name, ?
            FROM users
            WHERE username != '' OR full_name != ''
            """,
            (int(time.time()),),
        )

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def upsert_message(self, message: ParsedMessage) -> None:
        await self.conn.execute(
            """
            INSERT INTO messages (
                chat_id, message_id, sender_id, sender_name, msg_type, text, file_id,
                business_connection_id, is_owner, reply_to_message_id,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET
                sender_id = excluded.sender_id,
                sender_name = excluded.sender_name,
                msg_type = excluded.msg_type,
                text = excluded.text,
                file_id = excluded.file_id,
                business_connection_id = excluded.business_connection_id,
                is_owner = excluded.is_owner,
                reply_to_message_id = excluded.reply_to_message_id,
                updated_at = excluded.updated_at
            """,
            (
                message.chat_id,
                message.message_id,
                message.sender_id,
                message.sender_name,
                message.msg_type,
                message.text,
                message.file_id,
                message.business_connection_id,
                int(message.is_owner),
                message.reply_to_message_id,
                message.timestamp,
                message.timestamp,
            ),
        )
        await self.conn.commit()

    async def upsert_profile(
        self,
        user_id: int,
        *,
        username: str | None = None,
        full_name: str | None = None,
        now: int | None = None,
        update_full_name: bool = True,
    ) -> None:
        """Remember a Telegram user's username and display name.

        Empty values never overwrite already stored non-empty values, so a
        later message without a username (or a deleted username) does not
        erase useful profile data. One compact row per unique user is kept.
        ``update_full_name=False`` keeps an existing non-empty full name
        (used for outgoing messages where only the chat title is known).
        """
        if not user_id:
            return
        clean_username = _clean_username(username)
        clean_full_name = str(full_name or "").strip()[:128]
        if not clean_username and not clean_full_name:
            return
        timestamp = int(time.time()) if now is None else now
        await self.conn.execute(
            """
            INSERT INTO profiles (user_id, username, full_name, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = CASE
                    WHEN excluded.username != '' THEN excluded.username
                    ELSE profiles.username
                END,
                full_name = CASE
                    WHEN excluded.full_name = '' THEN profiles.full_name
                    WHEN ? = 0 AND profiles.full_name != '' THEN profiles.full_name
                    ELSE excluded.full_name
                END,
                updated_at = excluded.updated_at
            """,
            (
                int(user_id),
                clean_username,
                clean_full_name,
                timestamp,
                1 if update_full_name else 0,
            ),
        )
        await self.conn.commit()

    async def get_profile(self, user_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM profiles WHERE user_id = ?", (int(user_id),)
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is not None:
            return dict(row)
        # Fall back to the bot users table for owners/users created before
        # profiles existed (e.g. when the migration backfill did not run).
        cursor = await self.conn.execute(
            "SELECT username, full_name FROM users WHERE user_id = ?",
            (int(user_id),),
        )
        user_row = await cursor.fetchone()
        await cursor.close()
        if user_row is None:
            return None
        username = str(user_row["username"] or "")
        full_name = str(user_row["full_name"] or "")
        if not username and not full_name:
            return None
        return {
            "user_id": int(user_id),
            "username": username,
            "full_name": full_name,
            "updated_at": 0,
        }

    async def get_business_owners(self) -> list[int]:
        """Return distinct owner IDs that have a saved business connection."""
        cursor = await self.conn.execute(
            "SELECT DISTINCT user_id FROM business_connections ORDER BY user_id ASC"
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [int(row[0]) for row in rows]

    async def get_message(self, chat_id: int, message_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM messages WHERE chat_id = ? AND message_id = ?",
            (chat_id, message_id),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return dict(row) if row is not None else None

    async def get_connection(self, connection_id: str) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM business_connections WHERE connection_id = ?",
            (connection_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return dict(row) if row is not None else None

    async def get_owner_connection_ids(self, user_id: int) -> list[str]:
        """All business connection IDs that belong to one Telegram user.

        A user can reconnect Telegram Business (new connection_id, old one
        kept as disabled), so messages saved earlier may belong to an older
        connection of the same owner.
        """
        cursor = await self.conn.execute(
            "SELECT connection_id FROM business_connections WHERE user_id = ?",
            (user_id,),
        )
        rows = await cursor.fetchall()
        await cursor.close()
        return [str(row[0]) for row in rows]

    async def register_user(
        self,
        user_id: int,
        referrer_id: int | None = None,
        now: int | None = None,
        username: str | None = None,
        full_name: str | None = None,
    ) -> bool:
        """Remember the first /start of a user; return ``True`` if newly seen.

        Optional profile fields (username/full_name) are kept fresh so the
        admin panel can find users by @username or name.
        """
        timestamp = int(time.time()) if now is None else now
        clean_username = (username or "").strip().lstrip("@")[:64]
        clean_full_name = (full_name or "").strip()[:128]
        cursor = await self.conn.execute(
            """
            INSERT OR IGNORE INTO users (
                user_id, first_seen_at, referrer_id, username, full_name
            )
            VALUES (?, ?, ?, ?, ?)
            """,
            (user_id, timestamp, referrer_id, clean_username, clean_full_name),
        )
        inserted = cursor.rowcount > 0
        await cursor.close()
        if not inserted and (clean_username or clean_full_name):
            await self.conn.execute(
                """
                UPDATE users
                SET username = CASE WHEN ? != '' THEN ? ELSE username END,
                    full_name = CASE WHEN ? != '' THEN ? ELSE full_name END
                WHERE user_id = ?
                """,
                (
                    clean_username, clean_username,
                    clean_full_name, clean_full_name,
                    user_id,
                ),
            )
        await self.conn.commit()
        return inserted

    async def get_owner_stats(self, user_id: int) -> dict[str, int]:
        """Return saved/deleted statistics for all connections of an owner."""
        connection_ids = await self.get_owner_connection_ids(user_id)
        if not connection_ids:
            return {"saved_messages": 0, "saved_media": 0}
        placeholders = ",".join("?" for _ in connection_ids)
        cursor = await self.conn.execute(
            f"""
            SELECT
                COALESCE(SUM(
                    CASE
                        WHEN is_deleted = 1 AND (sender_id IS NULL OR sender_id != ?)
                        THEN 1 ELSE 0
                    END
                ), 0) AS saved_messages,
                COALESCE(SUM(
                    CASE WHEN msg_type != ? THEN 1 ELSE 0 END
                ), 0) AS saved_media
            FROM messages
            WHERE business_connection_id IN ({placeholders})
            """,
            (user_id, TEXT_TYPE, *connection_ids),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return {
            "saved_messages": int(row["saved_messages"]) if row is not None else 0,
            "saved_media": int(row["saved_media"]) if row is not None else 0,
        }

    async def delete_owner_messages(self, user_id: int) -> int:
        """Delete all saved messages/media of an owner's connections."""
        connection_ids = await self.get_owner_connection_ids(user_id)
        if not connection_ids:
            return 0
        placeholders = ",".join("?" for _ in connection_ids)
        async with self._delete_lock:
            cursor = await self.conn.execute(
                f"DELETE FROM messages WHERE business_connection_id IN ({placeholders})",
                tuple(connection_ids),
            )
            deleted = int(cursor.rowcount or 0)
            await cursor.close()
            await self.conn.commit()
        return deleted

    async def get_owner_chat_peer_name(self, user_id: int, chat_id: int) -> str:
        """Latest non-empty incoming sender name for an owner's chat."""
        connection_ids = await self.get_owner_connection_ids(user_id)
        if not connection_ids:
            return ""
        placeholders = ",".join("?" for _ in connection_ids)
        cursor = await self.conn.execute(
            f"""
            SELECT sender_name FROM messages
            WHERE chat_id = ?
              AND business_connection_id IN ({placeholders})
              AND is_owner = 0
              AND sender_name != ''
            ORDER BY updated_at DESC, message_id DESC
            LIMIT 1
            """,
            (int(chat_id), *connection_ids),
        )
        peer = await cursor.fetchone()
        await cursor.close()
        return str(peer["sender_name"]) if peer is not None else ""

    async def _fill_chat_profiles(self, chat: dict[str, Any]) -> None:
        """Attach owner/peer profile fields to a chat summary dict."""
        owner_id = int(chat.get("owner_id") or 0)
        chat_id = int(chat.get("chat_id") or 0)
        owner_profile = await self.get_profile(owner_id) if owner_id else None
        peer_profile = await self.get_profile(chat_id) if chat_id else None
        owner_p = owner_profile or {}
        peer_p = peer_profile or {}
        peer_name = str(peer_p.get("full_name") or "").strip()
        if not peer_name:
            peer_name = await self.get_owner_chat_peer_name(owner_id, chat_id)
        chat["owner_name"] = str(owner_p.get("full_name") or "").strip()
        chat["owner_username"] = _clean_username(owner_p.get("username"))
        chat["peer_name"] = peer_name
        chat["peer_username"] = _clean_username(peer_p.get("username"))

    async def get_owner_chats(self, user_id: int) -> list[dict[str, Any]]:
        """List chats saved for all business connections of an owner."""
        connection_ids = await self.get_owner_connection_ids(user_id)
        if not connection_ids:
            return []
        placeholders = ",".join("?" for _ in connection_ids)
        cursor = await self.conn.execute(
            f"""
            SELECT
                chat_id,
                COUNT(*) AS message_count,
                MAX(updated_at) AS last_at
            FROM messages
            WHERE business_connection_id IN ({placeholders})
            GROUP BY chat_id
            ORDER BY last_at DESC, chat_id ASC
            """,
            tuple(connection_ids),
        )
        chats = [dict(row) for row in await cursor.fetchall()]
        await cursor.close()
        for chat in chats:
            chat["owner_id"] = int(user_id)
            await self._fill_chat_profiles(chat)
        return chats

    async def get_log_chats(
        self, *, limit: int, offset: int
    ) -> tuple[list[dict[str, Any]], int]:
        """List chats across all business owners, newest first."""
        cursor = await self.conn.execute(
            """
            SELECT
                bc.user_id AS owner_id,
                m.chat_id AS chat_id,
                COUNT(*) AS message_count,
                MAX(m.updated_at) AS last_at
            FROM messages m
            JOIN business_connections bc
              ON bc.connection_id = m.business_connection_id
            GROUP BY bc.user_id, m.chat_id
            ORDER BY last_at DESC, m.chat_id ASC
            LIMIT ? OFFSET ?
            """,
            (int(limit), int(offset)),
        )
        chats = [dict(row) for row in await cursor.fetchall()]
        await cursor.close()
        cursor = await self.conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM (
                SELECT 1
                FROM messages m
                JOIN business_connections bc
                  ON bc.connection_id = m.business_connection_id
                GROUP BY bc.user_id, m.chat_id
            )
            """
        )
        count_row = await cursor.fetchone()
        await cursor.close()
        total = int(count_row["cnt"]) if count_row is not None else 0
        for chat in chats:
            await self._fill_chat_profiles(chat)
        return chats, total

    async def get_owner_chat_message(
        self, user_id: int, chat_id: int, message_id: int
    ) -> dict[str, Any] | None:
        """Return one saved message of an owner's chat (used for copying)."""
        connection_ids = await self.get_owner_connection_ids(user_id)
        if not connection_ids:
            return None
        placeholders = ",".join("?" for _ in connection_ids)
        cursor = await self.conn.execute(
            f"""
            SELECT * FROM messages
            WHERE chat_id = ? AND message_id = ?
              AND business_connection_id IN ({placeholders})
            """,
            (int(chat_id), int(message_id), *connection_ids),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return dict(row) if row is not None else None

    async def get_owner_chat_messages_page(
        self,
        user_id: int,
        chat_id: int,
        *,
        limit: int,
        offset: int,
    ) -> tuple[list[dict[str, Any]], int]:
        """Return one newest-first page of saved messages for an owner's chat."""
        connection_ids = await self.get_owner_connection_ids(user_id)
        if not connection_ids:
            return [], 0
        placeholders = ",".join("?" for _ in connection_ids)
        cursor = await self.conn.execute(
            f"""
            SELECT COUNT(*) AS cnt FROM messages
            WHERE chat_id = ? AND business_connection_id IN ({placeholders})
            """,
            (chat_id, *connection_ids),
        )
        count_row = await cursor.fetchone()
        await cursor.close()
        total = int(count_row["cnt"]) if count_row is not None else 0
        if total == 0:
            return [], 0
        cursor = await self.conn.execute(
            f"""
            SELECT * FROM messages
            WHERE chat_id = ? AND business_connection_id IN ({placeholders})
            ORDER BY updated_at DESC, message_id DESC
            LIMIT ? OFFSET ?
            """,
            (chat_id, *connection_ids, int(limit), int(offset)),
        )
        rows = [dict(row) for row in await cursor.fetchall()]
        await cursor.close()
        return rows, total

    async def get_user_admin_info(self, user_id: int) -> dict[str, Any]:
        """Collect everything the admin card shows before deleting a user."""
        cursor = await self.conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        )
        user_row = await cursor.fetchone()
        await cursor.close()

        cursor = await self.conn.execute(
            "SELECT * FROM subscriptions WHERE user_id = ?", (user_id,)
        )
        sub_row = await cursor.fetchone()
        await cursor.close()

        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(stars), 0) AS stars "
            "FROM payments WHERE user_id = ?",
            (user_id,),
        )
        payment_row = await cursor.fetchone()
        await cursor.close()

        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM promo_redemptions WHERE user_id = ?",
            (user_id,),
        )
        promo_row = await cursor.fetchone()
        await cursor.close()

        cursor = await self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM users WHERE referrer_id = ?",
            (user_id,),
        )
        referral_row = await cursor.fetchone()
        await cursor.close()

        connection_ids = await self.get_owner_connection_ids(user_id)
        messages_count = 0
        if connection_ids:
            placeholders = ",".join("?" for _ in connection_ids)
            cursor = await self.conn.execute(
                f"SELECT COUNT(*) AS cnt FROM messages "
                f"WHERE business_connection_id IN ({placeholders})",
                tuple(connection_ids),
            )
            msg_row = await cursor.fetchone()
            await cursor.close()
            messages_count = int(msg_row["cnt"]) if msg_row is not None else 0

        return {
            "user": dict(user_row) if user_row is not None else None,
            "subscription": dict(sub_row) if sub_row is not None else None,
            "payments_count": int(payment_row["cnt"]) if payment_row is not None else 0,
            "payments_stars": int(payment_row["stars"]) if payment_row is not None else 0,
            "promo_redemptions": int(promo_row["cnt"]) if promo_row is not None else 0,
            "referrals_count": int(referral_row["cnt"]) if referral_row is not None else 0,
            "connection_ids": connection_ids,
            "connections_count": len(connection_ids),
            "messages_count": messages_count,
        }

    async def admin_delete_user(self, user_id: int, mode: str) -> dict[str, int]:
        """Delete a user's data by ID for tests/anti-cheat.

        Modes:
        - ``reset``: users, subscriptions, payments and promo redemptions;
        - ``messages``: saved messages of the user's business connections;
        - ``all``: both of the above plus the business connections themselves.
        """
        if mode not in ADMIN_DELETE_MODE_TITLES:
            raise ValueError(f"Неизвестный режим удаления: {mode}")
        counts = {
            "users": 0,
            "subscriptions": 0,
            "payments": 0,
            "promo_redemptions": 0,
            "messages": 0,
            "connections": 0,
        }
        connection_ids = await self.get_owner_connection_ids(user_id)
        async with self._delete_lock:
            if mode in {"messages", "all"} and connection_ids:
                placeholders = ",".join("?" for _ in connection_ids)
                cursor = await self.conn.execute(
                    f"DELETE FROM messages WHERE business_connection_id IN ({placeholders})",
                    tuple(connection_ids),
                )
                counts["messages"] = int(cursor.rowcount or 0)
                await cursor.close()
            if mode == "all":
                cursor = await self.conn.execute(
                    "DELETE FROM business_connections WHERE user_id = ?",
                    (user_id,),
                )
                counts["connections"] = int(cursor.rowcount or 0)
                await cursor.close()
            if mode in {"reset", "all"}:
                cursor = await self.conn.execute(
                    "SELECT code, COUNT(*) AS cnt FROM promo_redemptions "
                    "WHERE user_id = ? GROUP BY code",
                    (user_id,),
                )
                promo_rows = await cursor.fetchall()
                await cursor.close()
                for promo_row in promo_rows:
                    await self.conn.execute(
                        "UPDATE promo_codes SET uses = MAX(uses - ?, 0) WHERE code = ?",
                        (int(promo_row["cnt"]), str(promo_row["code"])),
                    )
                for table, key in (
                    ("promo_redemptions", "promo_redemptions"),
                    ("payments", "payments"),
                    ("subscriptions", "subscriptions"),
                    ("users", "users"),
                ):
                    cursor = await self.conn.execute(
                        f"DELETE FROM {table} WHERE user_id = ?",
                        (user_id,),
                    )
                    counts[key] = int(cursor.rowcount or 0)
                    await cursor.close()
            await self.conn.commit()
        return counts

    async def claim_deleted(
        self,
        chat_id: int,
        message_ids: Sequence[int],
        connection_ids: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Atomically mark messages as deleted and return the newly claimed rows.

        Rows are kept in SQLite as history (``is_deleted=1``, ``deleted_at``).
        Already-deleted rows are not returned, preventing duplicate notifications.
        When several business accounts are connected, ``connection_ids`` scopes
        the claim to the connections of the account that received the update
        (including older reconnects of the same owner).
        """
        ids = list(dict.fromkeys(int(mid) for mid in message_ids))
        if not ids:
            return []

        placeholders = ",".join("?" for _ in ids)
        now = int(time.time())
        conn_filter = ""
        conn_params: list[Any] = []
        if connection_ids:
            conn_placeholders = ",".join("?" for _ in connection_ids)
            conn_filter = f" AND business_connection_id IN ({conn_placeholders})"
            conn_params = list(connection_ids)

        select_params: list[Any] = [chat_id, *ids, *conn_params]

        async with self._delete_lock:
            cursor = await self.conn.execute(
                f"""
                SELECT * FROM messages
                WHERE chat_id = ? AND message_id IN ({placeholders})
                  AND is_deleted = 0{conn_filter}
                ORDER BY message_id ASC
                """,
                tuple(select_params),
            )
            rows = [dict(row) for row in await cursor.fetchall()]
            await cursor.close()

            if rows:
                claimed_ids = [int(row["message_id"]) for row in rows]
                update_placeholders = ",".join("?" for _ in claimed_ids)
                update_params: list[Any] = [now, chat_id, *claimed_ids, *conn_params]
                await self.conn.execute(
                    f"""
                    UPDATE messages
                    SET is_deleted = 1, deleted_at = ?
                    WHERE chat_id = ? AND message_id IN ({update_placeholders}){conn_filter}
                    """,
                    tuple(update_params),
                )
                await self.conn.commit()

        return rows

    async def save_connection(self, connection: BusinessConnection) -> None:
        await self.conn.execute(
            """
            INSERT INTO business_connections (
                connection_id, user_id, user_chat_id, is_enabled, updated_at
            )
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(connection_id) DO UPDATE SET
                user_id = excluded.user_id,
                user_chat_id = excluded.user_chat_id,
                is_enabled = excluded.is_enabled,
                updated_at = excluded.updated_at
            """,
            (
                connection.id,
                connection.user.id,
                connection.user_chat_id,
                int(connection.is_enabled),
                int(time.time()),
            ),
        )
        await self.conn.commit()

    async def get_subscription(self, user_id: int) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM subscriptions WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        return dict(row) if row is not None else None

    async def add_subscription_payment(
        self,
        *,
        user_id: int,
        plan_id: str,
        stars: int,
        days: int,
        charge_id: str,
        now: int | None = None,
    ) -> tuple[int, bool]:
        """Credit a paid plan and return ``(paid_until, credited)``.

        A repeated ``charge_id`` (Telegram retry) is not credited twice.
        A new period is added to the end of the current active period, so
        renewing early does not lose already paid days. A lifetime subscription
        is never downgraded by a payment.
        """
        timestamp = int(time.time()) if now is None else now
        async with self._subscription_lock:
            cursor = await self.conn.execute(
                "SELECT 1 FROM payments WHERE charge_id = ?",
                (charge_id,),
            )
            existing_payment = await cursor.fetchone()
            await cursor.close()
            if existing_payment is not None:
                row = await self.get_subscription(user_id)
                return (int(row["paid_until"]) if row else 0, False)

            cursor = await self.conn.execute(
                "SELECT paid_until, lifetime FROM subscriptions WHERE user_id = ?",
                (user_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            current_until = int(row["paid_until"]) if row is not None else 0
            lifetime = int(row["lifetime"]) if row is not None else 0
            if lifetime:
                # Already active forever: keep the lifetime status and period.
                paid_until = current_until
            else:
                paid_until = max(timestamp, current_until) + days * 86400

            await self.conn.execute(
                """
                INSERT INTO subscriptions (user_id, paid_until, lifetime, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    paid_until = excluded.paid_until,
                    lifetime = MAX(subscriptions.lifetime, excluded.lifetime),
                    updated_at = excluded.updated_at
                """,
                (user_id, paid_until, lifetime, timestamp),
            )
            await self.conn.execute(
                """
                INSERT INTO payments (
                    charge_id, user_id, plan_id, stars, days, paid_until, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (charge_id, user_id, plan_id, stars, days, paid_until, timestamp),
            )
            await self.conn.commit()
            return paid_until, True

    async def grant_subscription(
        self,
        *,
        user_id: int,
        plan_id: str,
        days: int = 0,
        forever: bool = False,
        now: int | None = None,
    ) -> tuple[int, bool]:
        """Grant a free subscription from the admin.

        Returns ``(paid_until, lifetime)``. A timed grant extends the current
        active period (or starts from now if it expired), just like a paid
        renewal. A lifetime grant sets ``lifetime = 1`` and is never downgraded
        by a later timed grant.
        """
        timestamp = int(time.time()) if now is None else now
        async with self._subscription_lock:
            cursor = await self.conn.execute(
                "SELECT paid_until, lifetime FROM subscriptions WHERE user_id = ?",
                (user_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            current_until = int(row["paid_until"]) if row is not None else 0
            was_lifetime = bool(row["lifetime"]) if row is not None else False

            if forever or was_lifetime:
                lifetime = 1
                paid_until = 0
            else:
                lifetime = 0
                paid_until = max(timestamp, current_until) + days * 86400

            await self.conn.execute(
                """
                INSERT INTO subscriptions (user_id, paid_until, lifetime, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    paid_until = excluded.paid_until,
                    lifetime = MAX(subscriptions.lifetime, excluded.lifetime),
                    updated_at = excluded.updated_at
                """,
                (user_id, paid_until, lifetime, timestamp),
            )
            await self.conn.commit()
            return paid_until, bool(lifetime)

    async def create_promo_code(
        self,
        *,
        code: str,
        days: int = 0,
        lifetime: bool = False,
        max_uses: int = 0,
        now: int | None = None,
    ) -> None:
        """Create or replace a promo code. ``max_uses=0`` means unlimited."""
        timestamp = int(time.time()) if now is None else now
        normalized = normalize_promo_code(code)
        await self.conn.execute(
            "DELETE FROM promo_redemptions WHERE code = ?", (normalized,)
        )
        await self.conn.execute(
            """
            INSERT INTO promo_codes (code, days, lifetime, max_uses, uses, created_at)
            VALUES (?, ?, ?, ?, 0, ?)
            ON CONFLICT(code) DO UPDATE SET
                days = excluded.days,
                lifetime = excluded.lifetime,
                max_uses = excluded.max_uses,
                uses = 0,
                created_at = excluded.created_at
            """,
            (normalized, int(days), int(lifetime), int(max_uses), timestamp),
        )
        await self.conn.commit()

    async def redeem_promo_code(
        self,
        code: str,
        user_id: int,
        now: int | None = None,
    ) -> tuple[str, int, bool, int]:
        """Redeem a promo code and credit its bonus days.

        Returns ``(status, paid_until, lifetime, bonus_days)`` where status is
        ``ok``, ``not_found``, ``already`` or ``exhausted``.
        """
        timestamp = int(time.time()) if now is None else now
        normalized = normalize_promo_code(code)
        async with self._subscription_lock:
            cursor = await self.conn.execute(
                "SELECT * FROM promo_codes WHERE code = ?", (normalized,)
            )
            promo = await cursor.fetchone()
            await cursor.close()
            if promo is None:
                return ("not_found", 0, False, 0)

            cursor = await self.conn.execute(
                "SELECT 1 FROM promo_redemptions WHERE code = ? AND user_id = ?",
                (normalized, user_id),
            )
            already = await cursor.fetchone()
            await cursor.close()
            if already is not None:
                return ("already", 0, False, 0)

            max_uses = int(promo["max_uses"])
            uses = int(promo["uses"])
            if max_uses > 0 and uses >= max_uses:
                return ("exhausted", 0, False, 0)

            promo_lifetime = bool(promo["lifetime"])
            promo_days = int(promo["days"])
            cursor = await self.conn.execute(
                "SELECT paid_until, lifetime FROM subscriptions WHERE user_id = ?",
                (user_id,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            current_until = int(row["paid_until"]) if row is not None else 0
            was_lifetime = bool(row["lifetime"]) if row is not None else False

            if promo_lifetime or was_lifetime:
                lifetime = 1
                paid_until = 0
            else:
                lifetime = 0
                paid_until = max(timestamp, current_until) + promo_days * 86400

            await self.conn.execute(
                """
                INSERT INTO promo_redemptions (code, user_id, redeemed_at)
                VALUES (?, ?, ?)
                """,
                (normalized, user_id, timestamp),
            )
            await self.conn.execute(
                "UPDATE promo_codes SET uses = uses + 1 WHERE code = ?",
                (normalized,),
            )
            await self.conn.execute(
                """
                INSERT INTO subscriptions (user_id, paid_until, lifetime, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    paid_until = excluded.paid_until,
                    lifetime = MAX(subscriptions.lifetime, excluded.lifetime),
                    updated_at = excluded.updated_at
                """,
                (user_id, paid_until, lifetime, timestamp),
            )
            await self.conn.commit()
            return ("ok", paid_until, bool(lifetime), promo_days)

    async def get_payment(self, charge_id: str) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM payments WHERE charge_id = ?", (charge_id,)
        )
        row = await cursor.fetchone()
        await cursor.close()
        return dict(row) if row is not None else None

    async def mark_payment_refunded(
        self, charge_id: str, now: int | None = None
    ) -> None:
        timestamp = int(time.time()) if now is None else now
        await self.conn.execute(
            "UPDATE payments SET refunded_at = ? WHERE charge_id = ?",
            (timestamp, charge_id),
        )
        await self.conn.commit()

    # ----- backup, admin stats, user search, expiry, retention -------------

    BACKUP_TABLES = (
        "users",
        "business_connections",
        "messages",
        "subscriptions",
        "payments",
        "promo_codes",
        "promo_redemptions",
        "profiles",
    )

    async def export_backup(self) -> dict[str, Any]:
        """Return a JSON-serialisable dump of every table."""
        tables: dict[str, list[dict[str, Any]]] = {}
        for table in self.BACKUP_TABLES:
            cursor = await self.conn.execute(f"SELECT * FROM {table}")
            rows = [dict(row) for row in await cursor.fetchall()]
            await cursor.close()
            tables[table] = rows
        return {
            "format": "dialog-safe-backup-v1",
            "exported_at": int(time.time()),
            "tables": tables,
        }

    async def get_admin_stats(self, now: int | None = None) -> dict[str, int]:
        """Aggregate metrics for the admin panel (no personal data)."""
        timestamp = int(time.time()) if now is None else now
        msk_now = datetime.fromtimestamp(timestamp, MSK)
        day_start = int(
            msk_now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        )
        week_start = timestamp - 7 * 86400
        month_start = timestamp - 30 * 86400

        async def scalar(sql: str, params: Sequence[Any] = ()) -> int:
            cursor = await self.conn.execute(sql, tuple(params))
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return 0
            value = row[0] if not isinstance(row, dict) else next(iter(row.values()))
            return int(value or 0)

        stats = {
            "users_total": await scalar("SELECT COUNT(*) FROM users"),
            "users_today": await scalar(
                "SELECT COUNT(*) FROM users WHERE first_seen_at >= ?", (day_start,)
            ),
            "users_week": await scalar(
                "SELECT COUNT(*) FROM users WHERE first_seen_at >= ?", (week_start,)
            ),
            "users_month": await scalar(
                "SELECT COUNT(*) FROM users WHERE first_seen_at >= ?", (month_start,)
            ),
            "referrals_total": await scalar(
                "SELECT COUNT(*) FROM users WHERE referrer_id IS NOT NULL"
            ),
            "connections_total": await scalar(
                "SELECT COUNT(*) FROM business_connections"
            ),
            "connections_enabled": await scalar(
                "SELECT COUNT(*) FROM business_connections WHERE is_enabled = 1"
            ),
            "messages_total": await scalar("SELECT COUNT(*) FROM messages"),
            "messages_media": await scalar(
                "SELECT COUNT(*) FROM messages WHERE msg_type != ?", (TEXT_TYPE,)
            ),
            "messages_deleted": await scalar(
                "SELECT COUNT(*) FROM messages WHERE is_deleted = 1"
            ),
            "messages_today": await scalar(
                "SELECT COUNT(*) FROM messages WHERE created_at >= ?", (day_start,)
            ),
            "subs_active": await scalar(
                "SELECT COUNT(*) FROM subscriptions "
                "WHERE lifetime = 1 OR paid_until > ?",
                (timestamp,),
            ),
            "subs_lifetime": await scalar(
                "SELECT COUNT(*) FROM subscriptions WHERE lifetime = 1"
            ),
            "subs_expiring": await scalar(
                "SELECT COUNT(*) FROM subscriptions "
                "WHERE lifetime = 0 AND paid_until > ? AND paid_until <= ?",
                (timestamp, timestamp + EXPIRY_REMINDER_WINDOW),
            ),
            "payments_count": await scalar("SELECT COUNT(*) FROM payments"),
            "payments_stars": await scalar(
                "SELECT COALESCE(SUM(stars), 0) FROM payments"
            ),
            "payments_buyers": await scalar(
                "SELECT COUNT(DISTINCT user_id) FROM payments"
            ),
            "payments_today_count": await scalar(
                "SELECT COUNT(*) FROM payments WHERE created_at >= ?", (day_start,)
            ),
            "payments_today_stars": await scalar(
                "SELECT COALESCE(SUM(stars), 0) FROM payments WHERE created_at >= ?",
                (day_start,),
            ),
            "refunds_count": await scalar(
                "SELECT COUNT(*) FROM payments WHERE refunded_at IS NOT NULL"
            ),
            "refunds_stars": await scalar(
                "SELECT COALESCE(SUM(stars), 0) FROM payments "
                "WHERE refunded_at IS NOT NULL"
            ),
            "promo_codes_count": await scalar("SELECT COUNT(*) FROM promo_codes"),
            "promo_redemptions_count": await scalar(
                "SELECT COUNT(*) FROM promo_redemptions"
            ),
        }
        return stats

    async def get_users_page(
        self, *, limit: int, offset: int
    ) -> tuple[list[dict[str, Any]], int]:
        """Newest-first page of registered users with their subscription."""
        cursor = await self.conn.execute("SELECT COUNT(*) AS cnt FROM users")
        row = await cursor.fetchone()
        await cursor.close()
        total = int(row["cnt"]) if row is not None else 0
        if total == 0:
            return [], 0
        cursor = await self.conn.execute(
            """
            SELECT u.user_id, u.first_seen_at, u.referrer_id, u.username, u.full_name,
                   s.paid_until, s.lifetime
            FROM users u
            LEFT JOIN subscriptions s ON s.user_id = u.user_id
            ORDER BY u.first_seen_at DESC, u.user_id ASC
            LIMIT ? OFFSET ?
            """,
            (int(limit), int(offset)),
        )
        rows = [dict(row) for row in await cursor.fetchall()]
        await cursor.close()
        return rows, total

    async def find_users(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        """Find users by numeric ID, @username/username or name substring."""
        raw = (query or "").strip()
        if not raw:
            return []
        base_sql = """
            SELECT u.user_id, u.first_seen_at, u.referrer_id, u.username, u.full_name,
                   s.paid_until, s.lifetime
            FROM users u
            LEFT JOIN subscriptions s ON s.user_id = u.user_id
        """
        if raw.isdigit():
            cursor = await self.conn.execute(
                base_sql + " WHERE u.user_id = ? LIMIT ?",
                (int(raw), int(limit)),
            )
        else:
            term = raw.lstrip("@").strip()
            if not term:
                return []
            like = f"%{term}%"
            cursor = await self.conn.execute(
                base_sql
                + " WHERE u.username LIKE ? COLLATE NOCASE"
                  " OR u.full_name LIKE ? COLLATE NOCASE"
                  " ORDER BY u.first_seen_at DESC LIMIT ?",
                (like, like, int(limit)),
            )
        rows = [dict(row) for row in await cursor.fetchall()]
        await cursor.close()
        return rows

    async def get_payments_page(
        self, *, limit: int, offset: int
    ) -> tuple[list[dict[str, Any]], int]:
        """Newest-first page of Star payments with buyer profile info."""
        cursor = await self.conn.execute("SELECT COUNT(*) AS cnt FROM payments")
        row = await cursor.fetchone()
        await cursor.close()
        total = int(row["cnt"]) if row is not None else 0
        if total == 0:
            return [], 0
        cursor = await self.conn.execute(
            """
            SELECT p.*, u.username, u.full_name
            FROM payments p
            LEFT JOIN users u ON u.user_id = p.user_id
            ORDER BY p.created_at DESC, p.charge_id ASC
            LIMIT ? OFFSET ?
            """,
            (int(limit), int(offset)),
        )
        rows = [dict(row) for row in await cursor.fetchall()]
        await cursor.close()
        return rows, total

    async def get_expiring_subscriptions(
        self,
        *,
        now: int | None = None,
        window: int = EXPIRY_REMINDER_WINDOW,
    ) -> list[dict[str, Any]]:
        """Active timed subscriptions expiring within ``window`` and not reminded yet."""
        timestamp = int(time.time()) if now is None else now
        cursor = await self.conn.execute(
            """
            SELECT user_id, paid_until FROM subscriptions
            WHERE lifetime = 0
              AND paid_until > ?
              AND paid_until <= ?
              AND expiry_notified_for != paid_until
            ORDER BY paid_until ASC, user_id ASC
            """,
            (timestamp, timestamp + int(window)),
        )
        rows = [dict(row) for row in await cursor.fetchall()]
        await cursor.close()
        return rows

    async def mark_expiry_notified(self, user_id: int, paid_until: int) -> None:
        await self.conn.execute(
            "UPDATE subscriptions SET expiry_notified_for = ? "
            "WHERE user_id = ? AND paid_until = ?",
            (int(paid_until), user_id, int(paid_until)),
        )
        await self.conn.commit()

    async def delete_old_messages(self, cutoff: int) -> int:
        """Delete saved messages created before ``cutoff`` (Unix timestamp)."""
        async with self._delete_lock:
            cursor = await self.conn.execute(
                "DELETE FROM messages WHERE created_at < ?", (int(cutoff),)
            )
            deleted = int(cursor.rowcount or 0)
            await cursor.close()
            await self.conn.commit()
        return deleted


# ---------------------------------------------------------------------------
# Bot handlers
# ---------------------------------------------------------------------------


class BusinessLogger:
    """Registers business handlers and routes notifications to each owner's DM."""

    def __init__(
        self,
        bot: Bot,
        db: Database,
        owner_id: int,
        bot_username: str = "",
        log_channel_id: int | None = None,
    ) -> None:
        self.bot = bot
        self.db = db
        # OWNER_ID from .env is the primary owner and the fallback for updates
        # where the business connection cannot be resolved.
        self.owner_id = owner_id
        # Used for referral links in the "Бесплатные дни" section.
        self.bot_username = (bot_username or "").strip().lstrip("@")
        # Supergroup/channel where a copy of every business message is posted.
        self.log_channel_id = log_channel_id
        # connection_id -> (owner user id, owner DM chat id)
        self._owner_cache: dict[str, tuple[int, int]] = {}
        # user_id -> timestamp of the last "subscription required" notice
        self._expired_notified_at: dict[int, int] = {}
        # Admin ID waiting for a user ID after /grant without arguments.
        self._awaiting_grant_for: int | None = None
        # Admin ID waiting for a user ID to delete from the DB via the admin panel.
        self._awaiting_delete_for: int | None = None
        # Admin ID waiting for a search query (ID or @username).
        self._awaiting_search_for: int | None = None
        # Admin ID waiting for "ID DAYS" (or just DAYS when target is prefilled).
        self._awaiting_days_for: int | None = None
        self._awaiting_days_target: int | None = None
        # Rate limit for unhandled error alerts to the owner.
        self._last_error_alert_at = 0
        # Users who pressed "Использовать промокод" and should send the code next.
        self._awaiting_promo_for: set[int] = set()
        self.router = Router(name="business_logger")
        self.router.message.register(self.handle_successful_payment, F.successful_payment)
        self.router.message.register(self.handle_start, CommandStart())
        self.router.message.register(self.handle_grant_command, Command("grant", "admin"))
        self.router.message.register(self.handle_backup_command, Command("backup"))
        self.router.message.register(self.handle_stars_command, Command("stars", "balance"))
        self.router.message.register(
            self.handle_paysupport_command, Command("paysupport", "support")
        )
        self.router.message.register(self.handle_terms_command, Command("terms"))
        self.router.message.register(self.handle_refund_command, Command("refund"))
        self.router.message.register(self.handle_promo_command, Command("promo"))
        self.router.message.register(self.handle_cancel_command, Command("cancel"))
        self.router.message.register(self.handle_chats_command, Command("chats"))
        self.router.message.register(self.handle_admin_grant_user_id, F.text)
        self.router.pre_checkout_query.register(self.handle_pre_checkout_query)
        self.router.callback_query.register(
            self.handle_callback_query, F.data.startswith("sub:")
        )
        self.router.callback_query.register(
            self.handle_menu_callback,
            F.data.startswith("menu:")
            | F.data.startswith("free:")
            | F.data.startswith("profile:")
            | F.data.startswith("support:")
            | F.data.startswith("media:"),
        )
        self.router.callback_query.register(
            self.handle_admin_callback, F.data.startswith("adm:")
        )
        self.router.callback_query.register(
            self.handle_log_callback, F.data.startswith("lc:")
        )
        self.router.business_connection.register(self.handle_business_connection)
        self.router.business_message.register(self.handle_business_message)
        self.router.edited_business_message.register(self.handle_edited_business_message)
        self.router.deleted_business_messages.register(self.handle_deleted_business_messages)
        self.router.errors.register(self.handle_error)

    async def _resolve_owner(self, connection_id: str | None) -> tuple[int, int]:
        """Return ``(owner_user_id, owner_dm_chat_id)`` for a connection.

        One bot can be connected to several Telegram Business accounts. Each
        connection has its own owner, and all notifications must go to that
        owner's DM instead of the primary ``OWNER_ID`` from ``.env``.
        """
        if not connection_id:
            return self.owner_id, self.owner_id

        cached = self._owner_cache.get(connection_id)
        if cached is not None:
            return cached

        row = await self.db.get_connection(connection_id)
        if row is not None:
            owner_user = int(row["user_id"])
            owner_chat = int(row.get("user_chat_id") or owner_user)
            self._owner_cache[connection_id] = (owner_user, owner_chat)
            return owner_user, owner_chat

        # Telegram may deliver business_message before business_connection.
        try:
            connection = await self.bot.get_business_connection(connection_id)
        except Exception:
            logger.exception(
                "Не удалось получить business connection %s; использую OWNER_ID=%s",
                connection_id,
                self.owner_id,
            )
            return self.owner_id, self.owner_id

        await self.db.save_connection(connection)
        await self._remember_user_profile(connection.user)
        owner_user = connection.user.id
        owner_chat = connection.user_chat_id or owner_user
        self._owner_cache[connection_id] = (owner_user, owner_chat)
        logger.info(
            "Обнаружено подключение %s: владелец %s, чат для уведомлений %s",
            connection_id,
            owner_user,
            owner_chat,
        )
        return owner_user, owner_chat

    async def _remember_user_profile(self, user: Any) -> None:
        """Best-effort profile upsert for a Telegram user object."""
        user_id = getattr(user, "id", None)
        if not user_id:
            return
        try:
            await self.db.upsert_profile(
                int(user_id),
                username=getattr(user, "username", "") or "",
                full_name=getattr(user, "full_name", "") or "",
            )
        except Exception:
            logger.warning(
                "Не удалось сохранить профиль пользователя %s", user_id, exc_info=True
            )

    async def _remember_profiles(
        self, record: ParsedMessage, owner_user: int
    ) -> None:
        """Best-effort upsert of owner/peer/sender profiles for a message."""
        try:
            sender_full = str(record.sender_name or "").strip()
            sender_full_name = "" if sender_full.startswith("@") else sender_full
            if record.is_owner and owner_user:
                await self.db.upsert_profile(
                    owner_user,
                    username=record.sender_username,
                    full_name=sender_full_name,
                )
            peer_full_name = record.chat_name
            peer_username = record.chat_username
            if (
                not record.is_owner
                and record.sender_id
                and record.sender_id == record.chat_id
            ):
                peer_full_name = sender_full_name or peer_full_name
                peer_username = record.sender_username or peer_username
            if record.chat_id and record.chat_id != owner_user:
                await self.db.upsert_profile(
                    record.chat_id,
                    username=peer_username,
                    full_name=peer_full_name,
                    update_full_name=not record.is_owner,
                )
            if (
                not record.is_owner
                and record.sender_id
                and record.sender_id != record.chat_id
                and record.sender_id != owner_user
            ):
                await self.db.upsert_profile(
                    record.sender_id,
                    username=record.sender_username,
                    full_name=sender_full_name,
                )
        except Exception:
            logger.warning(
                "Не удалось сохранить профили для чата %s", record.chat_id, exc_info=True
            )

    async def _safe_get_profile(self, user_id: int) -> dict[str, Any] | None:
        if not user_id:
            return None
        try:
            return await self.db.get_profile(int(user_id))
        except Exception:
            logger.warning(
                "Не удалось получить профиль пользователя %s", user_id, exc_info=True
            )
            return None

    def _main_keyboard(self, user_id: int) -> InlineKeyboardMarkup:
        """Main menu with the admin button shown only to OWNER_ID."""
        return build_main_keyboard(is_admin=(user_id == self.owner_id))

    async def _subscription_line(self, user_id: int) -> str:
        row = await self.db.get_subscription(user_id)
        paid_until = int(row["paid_until"]) if row is not None else 0
        lifetime = bool(row["lifetime"]) if row is not None else False
        return format_subscription_line(
            user_id,
            paid_until,
            owner_id=self.owner_id,
            lifetime=lifetime,
        )

    async def _main_menu_status(self, user_id: int) -> str:
        row = await self.db.get_subscription(user_id)
        paid_until = int(row["paid_until"]) if row is not None else 0
        lifetime = bool(row["lifetime"]) if row is not None else False
        return format_main_menu_status(
            user_id,
            paid_until,
            owner_id=self.owner_id,
            lifetime=lifetime,
        )

    async def _profile_status(self, user_id: int) -> str:
        row = await self.db.get_subscription(user_id)
        paid_until = int(row["paid_until"]) if row is not None else 0
        lifetime = bool(row["lifetime"]) if row is not None else False
        return format_profile_status(
            user_id,
            paid_until,
            owner_id=self.owner_id,
            lifetime=lifetime,
        )

    def _referral_link(self, user_id: int) -> str | None:
        return build_referral_link(self.bot_username, user_id)

    async def _has_access(self, user_id: int) -> bool:
        """OWNER_ID is the admin and always has access; others need a paid plan."""
        if user_id == self.owner_id:
            return True
        row = await self.db.get_subscription(user_id)
        if row is None:
            return False
        if row["lifetime"]:
            return True
        paid_until = int(row["paid_until"])
        return paid_until > int(time.time())

    async def _notify_subscription_required(self, user_id: int, chat_id: int) -> None:
        now = int(time.time())
        last = self._expired_notified_at.get(user_id, 0)
        if now - last < EXPIRED_NOTICE_INTERVAL:
            return
        self._expired_notified_at[user_id] = now
        await self._send_text(
            format_subscription_required(),
            chat_id=chat_id,
            reply_markup=self._main_keyboard(user_id),
        )

    # ----- sending helpers -------------------------------------------------

    async def _send_text(
        self,
        text: str,
        chat_id: int | None = None,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
        disable_notification: bool = False,
    ) -> bool:
        """Send an HTML message to the owner's private chat with the bot."""
        target = self.owner_id if chat_id is None else chat_id
        try:
            await self.bot.send_message(
                chat_id=target,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
                disable_notification=disable_notification,
            )
            return True
        except Exception:
            logger.exception("Не удалось отправить уведомление владельцу %s", target)
            return False

    async def _send_media_file(
        self,
        msg_type: str,
        file_id: str | InputFile,
        caption: str | None,
        chat_id: int | None = None,
        *,
        disable_notification: bool = False,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Any:
        """Send one media file (by file_id or upload) to the owner's DM.

        Returns the sent Message. Stickers and video notes cannot have captions
        in Telegram, so for them the caption is sent as a separate text message
        before the file.
        """
        target = self.owner_id if chat_id is None else chat_id

        def extra_kwargs() -> dict[str, Any]:
            kwargs: dict[str, Any] = {
                "disable_notification": disable_notification,
            }
            if reply_markup is not None:
                kwargs["reply_markup"] = reply_markup
            return kwargs

        if msg_type == "photo":
            return await self.bot.send_photo(
                chat_id=target,
                photo=file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                **extra_kwargs(),
            )
        if msg_type == "video":
            return await self.bot.send_video(
                chat_id=target,
                video=file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                **extra_kwargs(),
            )
        if msg_type == "voice":
            return await self.bot.send_voice(
                chat_id=target,
                voice=file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                **extra_kwargs(),
            )
        if msg_type == "animation":
            return await self.bot.send_animation(
                chat_id=target,
                animation=file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                **extra_kwargs(),
            )
        if msg_type == "document":
            return await self.bot.send_document(
                chat_id=target,
                document=file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                **extra_kwargs(),
            )
        if msg_type == "sticker":
            if caption:
                await self._send_text(
                    caption,
                    chat_id=target,
                    disable_notification=disable_notification,
                    reply_markup=reply_markup,
                )
                return await self.bot.send_sticker(
                    chat_id=target,
                    sticker=file_id,
                    disable_notification=disable_notification,
                )
            return await self.bot.send_sticker(
                chat_id=target,
                sticker=file_id,
                **extra_kwargs(),
            )
        if msg_type == "video_note":
            if caption:
                await self._send_text(
                    caption,
                    chat_id=target,
                    disable_notification=disable_notification,
                    reply_markup=reply_markup,
                )
                return await self.bot.send_video_note(
                    chat_id=target,
                    video_note=file_id,
                    disable_notification=disable_notification,
                )
            return await self.bot.send_video_note(
                chat_id=target,
                video_note=file_id,
                **extra_kwargs(),
            )
        raise ValueError(f"Неподдерживаемый тип медиа: {msg_type}")

    @staticmethod
    def _should_retry_via_download(exc: Exception) -> bool:
        """Errors that mean "this file_id can't be reused, re-upload the file".

        - Self-destructing (view-once) media: Telegram says
          "can't use file of type SelfDestructingPhoto as Photo".
        - Video notes / other files whose file reference expired:
          "Bad Request: FILE_REFERENCE_EXPIRED".
        """
        normalized = str(exc).lower().replace("-", "").replace(" ", "").replace("_", "")
        markers = (
            "selfdestruct",
            "filereferenceexpired",
            "filereference",
            "wrongfileidentifier",
        )
        return any(marker in normalized for marker in markers)

    async def _send_media_via_download(
        self,
        msg_type: str,
        file_id: str,
        caption: str | None,
        chat_id: int | None = None,
        *,
        disable_notification: bool = False,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> bool:
        """Fallback for file_ids that Telegram refuses to reuse directly.

        Self-destructing (view-once) media and expired file references cannot be
        passed to sendPhoto/sendVideoNote as file_id. Download the file through
        getFile and upload it to the owner's DM as a new regular file instead.
        """
        try:
            tg_file = await self.bot.get_file(file_id)
            if not tg_file.file_path:
                logger.warning("Telegram не вернул file_path для %s", msg_type)
                return False

            buffer = await self.bot.download_file(tg_file.file_path)
            if buffer is None:
                logger.warning("Не удалось скачать %s по file_path", msg_type)
                return False

            buffer.seek(0)
            data = buffer.read()
            if not data:
                logger.warning("Скачанный %s пуст", msg_type)
                return False

            filename = Path(tg_file.file_path).name or f"{msg_type}.bin"
            upload = BufferedInputFile(data, filename=filename)
            # Stickers and video notes cannot carry captions, so the caption was
            # already sent as a separate message during the failed first attempt.
            retry_caption = None if msg_type in {"sticker", "video_note"} else caption
            await self._send_media_file(
                msg_type,
                upload,
                retry_caption,
                chat_id=chat_id,
                disable_notification=disable_notification,
                reply_markup=reply_markup,
            )
            logger.info(
                "Медиа %s отправлено через скачивание и повторную загрузку (%s байт)",
                msg_type,
                len(data),
            )
            return True
        except Exception:
            logger.exception("Не удалось скачать и переслать медиа типа %s", msg_type)
            return False

    async def send_media_with_fallback(
        self,
        msg_type: str,
        file_id: str | None,
        caption: str,
        *,
        chat_id: int | None = None,
        missing_note: str = "Файл недоступен: отсутствует file_id.",
        failure_note: str = "Не удалось отправить файл по file_id.",
        disable_notification: bool = False,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> bool:
        """Send a media file; if that is impossible, still deliver the caption."""
        target = self.owner_id if chat_id is None else chat_id

        def text_kwargs() -> dict[str, Any]:
            kwargs: dict[str, Any] = {
                "chat_id": target,
                "disable_notification": disable_notification,
            }
            if reply_markup is not None:
                kwargs["reply_markup"] = reply_markup
            return kwargs

        if not file_id:
            await self._send_text(
                caption + f"\n\n⚠️ <i>{missing_note}</i>", **text_kwargs()
            )
            return False

        try:
            await self._send_media_file(
                msg_type,
                file_id,
                caption,
                chat_id=target,
                disable_notification=disable_notification,
                reply_markup=reply_markup,
            )
            return True
        except TelegramBadRequest as exc:
            if self._should_retry_via_download(exc):
                logger.info(
                    "Медиа %s нельзя переиспользовать по file_id (%s) — пробую скачать и отправить заново",
                    msg_type,
                    str(exc).split(":")[-1].strip(),
                )
                if await self._send_media_via_download(
                    msg_type,
                    file_id,
                    caption,
                    chat_id=target,
                    disable_notification=disable_notification,
                    reply_markup=reply_markup,
                ):
                    return True
            logger.exception(
                "Не удалось отправить медиа типа %s владельцу %s", msg_type, target
            )
            await self._send_text(
                caption + f"\n\n⚠️ <i>{failure_note}</i>", **text_kwargs()
            )
            return False
        except Exception:
            logger.exception(
                "Не удалось отправить медиа типа %s владельцу %s", msg_type, target
            )
            await self._send_text(
                caption + f"\n\n⚠️ <i>{failure_note}</i>", **text_kwargs()
            )
            return False

    async def _star_balance_line(self) -> str:
        """Human-readable current Stars balance of the bot owner."""
        try:
            balance = await self.bot.get_my_star_balance()
        except Exception as exc:
            logger.warning("Не удалось получить баланс Stars бота: %s", exc)
            return ""
        amount = int(getattr(balance, "amount", 0) or 0)
        return f"⭐ Баланс бота: <b>{amount}</b> Stars"

    # ----- handlers --------------------------------------------------------

    async def handle_start(self, message: Message) -> None:
        """/start in the bot DM: show the main menu and handle referral links."""
        if message.from_user is None:
            return
        user_id = message.from_user.id
        self._reset_awaiting_state(user_id)
        parts = (message.text or "").split(maxsplit=1)
        payload = parts[1].strip() if len(parts) > 1 else ""
        referrer_id: int | None = None
        if payload.startswith("ref_"):
            referrer_id = parse_telegram_user_id(payload[4:])
            if referrer_id == user_id:
                referrer_id = None
        is_new = await self.db.register_user(
            user_id,
            referrer_id=referrer_id,
            username=message.from_user.username,
            full_name=message.from_user.full_name,
        )
        await self._remember_user_profile(message.from_user)
        trial_days = 0
        if is_new:
            # One-time 7-day trial for each new user. The users table row makes
            # this truly one-time: repeated /start calls are not new anymore.
            # The admin always has access, so no trial row is needed for them.
            if user_id != self.owner_id:
                _, lifetime = await self.db.grant_subscription(
                    user_id=user_id,
                    plan_id="trial",
                    days=NEW_USER_TRIAL_DAYS,
                )
                if not lifetime:
                    trial_days = NEW_USER_TRIAL_DAYS
                logger.info(
                    "Новому пользователю %s выдан пробный период %s дн. (lifetime=%s)",
                    user_id,
                    NEW_USER_TRIAL_DAYS,
                    lifetime,
                )
            if referrer_id is not None:
                await self._apply_referral_bonus(referrer_id, message.from_user)
        await self._send_text(
            format_main_menu(
                await self._main_menu_status(user_id),
                trial_days=trial_days,
            ),
            chat_id=user_id,
            reply_markup=self._main_keyboard(user_id),
        )

    async def _apply_referral_bonus(self, referrer_id: int, invited_user: Any) -> None:
        """Credit +1 day to a referrer when a new user starts via their link."""
        paid_until, lifetime = await self.db.grant_subscription(
            user_id=referrer_id,
            plan_id="referral",
            days=REFERRAL_BONUS_DAYS,
        )
        self._expired_notified_at.pop(referrer_id, None)
        status_line = format_subscription_line(
            referrer_id,
            paid_until,
            owner_id=self.owner_id,
            lifetime=lifetime,
        )
        invited_id = getattr(invited_user, "id", None)
        name = html.escape(
            getattr(invited_user, "full_name", "") or str(invited_id or "Друг")
        )
        logger.info(
            "Реферальный бонус: referrer=%s invited=%s days=%s lifetime=%s",
            referrer_id,
            invited_id,
            REFERRAL_BONUS_DAYS,
            lifetime,
        )
        if lifetime:
            bonus_line = "У вас уже бессрочная подписка — доступ сохраняется навсегда."
        else:
            bonus_line = f"Вам начислен бонус: <b>+{REFERRAL_BONUS_DAYS} день</b> подписки."
        await self._send_text(
            "🎁 <b>Новый друг по вашей ссылке!</b>\n\n"
            f"👤 {name} запустил бота.\n"
            f"{bonus_line}\n{status_line}",
            chat_id=referrer_id,
            reply_markup=self._main_keyboard(referrer_id),
        )

    async def _send_admin_grant_menu(self, target_id: int, chat_id: int) -> None:
        status_line = await self._subscription_line(target_id)
        await self._send_text(
            format_admin_grant_menu(target_id, status_line),
            chat_id=chat_id,
            reply_markup=build_admin_grant_keyboard(target_id),
        )

    async def handle_grant_command(self, message: Message) -> None:
        """/grant [user_id] — let the admin grant a subscription by Telegram ID."""
        if message.from_user is None or message.from_user.id != self.owner_id:
            return
        self._reset_awaiting_state(self.owner_id)
        parts = (message.text or "").split(maxsplit=1)
        raw_id = parts[1].strip() if len(parts) > 1 else ""
        if not raw_id:
            self._awaiting_grant_for = self.owner_id
            await self._send_text(
                "🛠 <b>Выдача подписки</b>\n\n"
                "Введите Telegram ID пользователя (только цифры).\n"
                "Например: <code>123456789</code>\n\n"
                "Для отмены: /cancel",
                chat_id=self.owner_id,
            )
            return
        target_id = parse_telegram_user_id(raw_id)
        if target_id is None:
            self._awaiting_grant_for = self.owner_id
            await self._send_text(
                "❌ Некорректный ID. Отправьте положительное число цифрами, "
                "например <code>123456789</code>.\n\nДля отмены: /cancel",
                chat_id=self.owner_id,
            )
            return
        self._awaiting_grant_for = None
        await self._send_admin_grant_menu(target_id, chat_id=self.owner_id)

    async def handle_stars_command(self, message: Message) -> None:
        """/stars — show the bot's Telegram Stars balance and recent transactions."""
        if message.from_user is None or message.from_user.id != self.owner_id:
            return
        self._reset_awaiting_state(self.owner_id)
        try:
            balance = await self.bot.get_my_star_balance()
            transactions = await self.bot.get_star_transactions(limit=10)
        except Exception:
            logger.exception("Не удалось получить Stars-баланс бота")
            await self._send_text(
                "❌ Не удалось получить баланс Stars. Попробуйте позже.",
                chat_id=self.owner_id,
            )
            return

        amount = int(getattr(balance, "amount", 0) or 0)
        lines = [
            "⭐ <b>Stars на балансе бота</b>",
            "",
            f"💰 Доступно: <b>{amount}</b> Stars",
            "",
        ]
        txs = list(getattr(transactions, "transactions", []) or [])
        if txs:
            lines.append("🧾 <b>Последние операции</b>")
            for tx in txs[:10]:
                tx_amount = int(getattr(tx, "amount", 0) or 0)
                sign = "+" if tx_amount > 0 else ""
                tx_date = getattr(tx, "date", None)
                date_text = (
                    tx_date.strftime("%d.%m.%Y %H:%M")
                    if hasattr(tx_date, "strftime")
                    else ""
                )
                line = f"• {sign}{tx_amount} ⭐"
                if date_text:
                    line += f" — {date_text}"
                lines.append(line)
        else:
            lines.append("Операций пока нет.")

        lines.extend(
            [
                "",
                "<i>Stars зачисляются Telegram на баланс владельца бота автоматически "
                "после каждой оплаты подписки.</i>",
            ]
        )
        await self._send_text("\n".join(lines), chat_id=self.owner_id)

    async def alert_owner(self, text: str) -> None:
        """Send a service alert (HTML) to the primary owner's DM."""
        await self._send_text(
            f"🔔 <b>{BRAND_NAME}</b>\n\n{text}", chat_id=self.owner_id
        )

    async def handle_backup_command(self, message: Message) -> None:
        """/backup — owner receives a gzipped JSON dump of every table."""
        if message.from_user is None or message.from_user.id != self.owner_id:
            return
        self._reset_awaiting_state(self.owner_id)
        await self._send_backup(chat_id=self.owner_id)

    async def _send_backup(self, chat_id: int) -> bool:
        try:
            data = await self.db.export_backup()
        except Exception:
            logger.exception("Не удалось выгрузить бэкап БД")
            await self._send_text(
                "❌ Не удалось сформировать бэкап БД. Подробности в логах.",
                chat_id=chat_id,
            )
            return False
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        packed = gzip.compress(raw, compresslevel=6)
        stamp = datetime.now(MSK).strftime("%Y%m%d-%H%M%S")
        filename = f"dialog-safe-backup-{stamp}.json.gz"
        counts = {name: len(rows) for name, rows in data["tables"].items()}
        caption = (
            "💾 <b>Бэкап БД</b>\n"
            f"Файл: <code>{filename}</code>\n"
            f"Размер: {len(packed)} байт\n"
            f"Пользователей: {counts.get('users', 0)} · "
            f"подключений: {counts.get('business_connections', 0)} · "
            f"сообщений: {counts.get('messages', 0)} · "
            f"платежей: {counts.get('payments', 0)}"
        )
        try:
            await self.bot.send_document(
                chat_id=chat_id,
                document=BufferedInputFile(packed, filename=filename),
                caption=caption,
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            logger.exception("Не удалось отправить бэкап в чат %s", chat_id)
            await self._send_text(
                "❌ Не удалось отправить файл бэкапа "
                "(возможно, он слишком большой). Подробности в логах.",
                chat_id=chat_id,
            )
            return False
        logger.info(
            "Бэкап БД отправлен в чат %s: файл %s (%s байт), строк: %s",
            chat_id,
            filename,
            len(packed),
            counts,
        )
        return True

    async def handle_admin_grant_user_id(self, message: Message) -> None:
        """Handle plain text input: admin's target ID/search/days or a promo code."""
        if message.from_user is None:
            return
        user_id = message.from_user.id
        if user_id == self.owner_id and self._awaiting_search_for == self.owner_id:
            await self._handle_admin_search_input(message.text)
            return
        if user_id == self.owner_id and self._awaiting_days_for == self.owner_id:
            await self._handle_admin_days_input(
                message.text, self._awaiting_days_target
            )
            return
        if user_id == self.owner_id and self._awaiting_delete_for == self.owner_id:
            target_id = parse_telegram_user_id(message.text)
            if target_id is None:
                await self._send_text(
                    "❌ Некорректный ID. Отправьте положительное число цифрами, "
                    "например <code>123456789</code>.\n\nДля отмены: /cancel",
                    chat_id=self.owner_id,
                )
                return
            self._awaiting_delete_for = None
            await self._send_admin_user_card(target_id, chat_id=self.owner_id)
            return
        if user_id == self.owner_id and self._awaiting_grant_for == self.owner_id:
            target_id = parse_telegram_user_id(message.text)
            if target_id is None:
                await self._send_text(
                    "❌ Некорректный ID. Отправьте положительное число цифрами, "
                    "например <code>123456789</code>.\n\nДля отмены: /cancel",
                    chat_id=self.owner_id,
                )
                return
            self._awaiting_grant_for = None
            await self._send_admin_grant_menu(target_id, chat_id=self.owner_id)
            return
        if user_id in self._awaiting_promo_for:
            await self._redeem_promo_code(user_id, message.text)

    async def handle_chats_command(self, message: Message) -> None:
        """/chats — owner-only saved chats list for the DM or log supergroup."""
        if message.from_user is None or message.from_user.id != self.owner_id:
            return
        chat_id = message.chat.id
        allowed = {self.owner_id}
        if self.log_channel_id is not None:
            allowed.add(self.log_channel_id)
        if chat_id not in allowed:
            return
        self._reset_awaiting_state(self.owner_id)
        await self._send_log_chats_page(chat_id, 0)

    async def _load_log_chats_page(
        self, page: int
    ) -> tuple[list[dict[str, Any]], int, int, int]:
        page = max(0, int(page))
        chats, total = await self.db.get_log_chats(
            limit=LOG_CHATS_PAGE_SIZE,
            offset=page * LOG_CHATS_PAGE_SIZE,
        )
        total_pages = max(
            1, (total + LOG_CHATS_PAGE_SIZE - 1) // LOG_CHATS_PAGE_SIZE
        )
        if page >= total_pages:
            page = total_pages - 1
            chats, total = await self.db.get_log_chats(
                limit=LOG_CHATS_PAGE_SIZE,
                offset=page * LOG_CHATS_PAGE_SIZE,
            )
        return chats, total, page, total_pages

    async def _send_log_chats_page(self, chat_id: int, page: int = 0) -> bool:
        chats, total, page, total_pages = await self._load_log_chats_page(page)
        return await self._send_text(
            format_log_chats_list(
                chats,
                total_chats=total,
                page=page,
                total_pages=total_pages,
            ),
            chat_id=chat_id,
            reply_markup=build_log_chats_keyboard(
                chats, page=page, total_pages=total_pages
            ),
            disable_notification=True,
        )

    async def _build_log_viewer(
        self, owner_id: int, chat_id: int, page: int = 0
    ) -> tuple[str, InlineKeyboardMarkup] | None:
        page = max(0, int(page))
        rows, total = await self.db.get_owner_chat_messages_page(
            owner_id,
            chat_id,
            limit=LOG_CHAT_MESSAGES_PAGE_SIZE,
            offset=page * LOG_CHAT_MESSAGES_PAGE_SIZE,
        )
        if total == 0:
            return None
        total_pages = max(
            1,
            (total + LOG_CHAT_MESSAGES_PAGE_SIZE - 1)
            // LOG_CHAT_MESSAGES_PAGE_SIZE,
        )
        if page >= total_pages:
            page = total_pages - 1
            rows, total = await self.db.get_owner_chat_messages_page(
                owner_id,
                chat_id,
                limit=LOG_CHAT_MESSAGES_PAGE_SIZE,
                offset=page * LOG_CHAT_MESSAGES_PAGE_SIZE,
            )
        owner_profile = await self._safe_get_profile(owner_id)
        peer_profile = await self._safe_get_profile(chat_id)
        peer_fallback = await self.db.get_owner_chat_peer_name(owner_id, chat_id)
        text = format_log_chat_viewer(
            owner_id,
            chat_id,
            owner_profile=owner_profile,
            peer_profile=peer_profile,
            peer_fallback_name=peer_fallback,
            rows=rows,
            total=total,
            page=page,
            total_pages=total_pages,
        )
        keyboard = build_log_chat_viewer_keyboard(
            owner_id,
            chat_id,
            rows,
            page=page,
            total_pages=total_pages,
        )
        return text, keyboard

    @staticmethod
    def _log_target_chat(callback: CallbackQuery) -> int:
        message = callback.message
        if message is not None:
            return int(message.chat.id)
        return int(callback.from_user.id)

    async def _edit_log_message(
        self,
        callback: CallbackQuery,
        text: str,
        reply_markup: InlineKeyboardMarkup,
    ) -> bool:
        message = callback.message
        if message is not None:
            try:
                await self.bot.edit_message_text(
                    chat_id=message.chat.id,
                    message_id=message.message_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
                return True
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return True
                logger.warning(
                    "Не удалось изменить сообщение лог-панели, отправляю новое"
                )
            except Exception:
                logger.warning(
                    "Не удалось изменить сообщение лог-панели, отправляю новое"
                )
        return await self._send_text(
            text,
            chat_id=self._log_target_chat(callback),
            reply_markup=reply_markup,
            disable_notification=True,
        )

    async def handle_log_callback(self, callback: CallbackQuery) -> None:
        """Owner-only inline buttons in log-channel posts and viewers."""
        if (
            callback.from_user is None
            or callback.from_user.id != self.owner_id
        ):
            await callback.answer("Недоступно.", show_alert=True)
            return
        self._reset_awaiting_state(callback.from_user.id)
        data = callback.data or ""

        if data == "lc:close":
            message = callback.message
            await callback.answer()
            if message is not None:
                try:
                    await self.bot.delete_message(
                        chat_id=message.chat.id,
                        message_id=message.message_id,
                    )
                except Exception:
                    logger.warning(
                        "Не удалось удалить сообщение лог-панели chat=%s message=%s",
                        message.chat.id,
                        message.message_id,
                    )
            return

        list_page = parse_log_list_payload(data)
        if list_page is not None:
            chats, total, page, total_pages = await self._load_log_chats_page(
                list_page
            )
            await callback.answer()
            await self._edit_log_message(
                callback,
                format_log_chats_list(
                    chats,
                    total_chats=total,
                    page=page,
                    total_pages=total_pages,
                ),
                build_log_chats_keyboard(
                    chats, page=page, total_pages=total_pages
                ),
            )
            return

        open_payload = parse_log_open_payload(data)
        if open_payload is not None:
            owner_id, chat_id = open_payload
            built = await self._build_log_viewer(owner_id, chat_id, 0)
            if built is None:
                await callback.answer(
                    "Чат не найден — возможно, сообщения уже удалены.",
                    show_alert=True,
                )
                return
            await callback.answer()
            text, keyboard = built
            await self._send_text(
                text,
                chat_id=self._log_target_chat(callback),
                reply_markup=keyboard,
                disable_notification=True,
            )
            return

        view_payload = parse_log_view_payload(data)
        if view_payload is not None:
            owner_id, chat_id, page = view_payload
            built = await self._build_log_viewer(owner_id, chat_id, page)
            if built is None:
                await callback.answer(
                    "Чат не найден — возможно, сообщения уже удалены.",
                    show_alert=True,
                )
                return
            await callback.answer()
            text, keyboard = built
            await self._edit_log_message(callback, text, keyboard)
            return

        copy_payload = parse_log_copy_payload(data)
        if copy_payload is not None:
            owner_id, chat_id, message_id, _page = copy_payload
            target_chat = self._log_target_chat(callback)
            row = await self.db.get_owner_chat_message(
                owner_id, chat_id, message_id
            )
            if row is None:
                await callback.answer(
                    "Сообщение не найдено — возможно, оно уже удалено по сроку хранения.",
                    show_alert=True,
                )
                return
            ok = await self.copy_saved_message_to_chat(
                owner_id,
                chat_id,
                message_id,
                target_chat,
                row=row,
            )
            if ok:
                await callback.answer("✅ Скопировано")
            else:
                await callback.answer(
                    "❌ Не удалось скопировать сообщение.",
                    show_alert=True,
                )
            return

        await callback.answer("Недоступно.", show_alert=True)

    async def _handle_admin_search_input(self, raw_text: str | None) -> None:
        self._reset_awaiting_state(self.owner_id)
        query = (raw_text or "").strip()
        if not query:
            await self._send_admin_search_prompt()
            return
        rows = await self.db.find_users(query)
        if not rows:
            await self._send_text(
                "🔍 <b>Поиск пользователей</b>\n\n"
                f"Запрос: <code>{escape_clip(query, 80)}</code>\n\n"
                "Ничего не найдено.",
                chat_id=self.owner_id,
                reply_markup=build_back_keyboard("adm:menu"),
            )
            return
        if len(rows) == 1:
            target_id = int(rows[0]["user_id"])
            info = await self.db.get_user_admin_info(target_id)
            await self._send_text(
                format_admin_user_card(target_id, info, owner_id=self.owner_id),
                chat_id=self.owner_id,
                reply_markup=build_admin_user_card_keyboard(target_id, info),
            )
            return
        await self._send_text(
            format_admin_search_results(query, rows),
            chat_id=self.owner_id,
            reply_markup=build_admin_search_results_keyboard(rows),
        )

    async def _send_admin_search_prompt(self) -> None:
        self._awaiting_search_for = self.owner_id
        await self._send_text(
            "🔍 <b>Поиск пользователей</b>\n\n"
            "Отправьте Telegram ID, @username или часть имени.\n"
            "Например: <code>123456789</code> или <code>@ivan</code>\n\n"
            "Для отмены: /cancel",
            chat_id=self.owner_id,
            reply_markup=build_back_keyboard("adm:menu"),
        )

    async def _send_admin_days_prompt(self, target_id: int | None = None) -> None:
        self._awaiting_days_for = self.owner_id
        self._awaiting_days_target = target_id
        if target_id is None:
            text = (
                "📝 <b>Выдать дни подписки</b>\n\n"
                "Отправьте: <code>ID ДНИ</code> или <code>ID forever</code>\n"
                "Например: <code>123456789 7</code>\n\n"
                "Для отмены: /cancel"
            )
        else:
            text = (
                "📝 <b>Выдать дни подписки</b>\n\n"
                f"Пользователь: <code>{target_id}</code>\n"
                "Отправьте количество дней (1–3650) или <code>forever</code>.\n\n"
                "Для отмены: /cancel"
            )
        await self._send_text(
            text,
            chat_id=self.owner_id,
            reply_markup=build_back_keyboard("adm:menu"),
        )

    async def _handle_admin_days_input(
        self, raw_text: str | None, target_hint: int | None
    ) -> None:
        self._reset_awaiting_state(self.owner_id)
        parts = (raw_text or "").split()
        if target_hint is not None:
            if len(parts) != 1:
                await self._send_text(
                    "❌ Отправьте только количество дней (например <code>7</code>) "
                    "или <code>forever</code>.\n\nДля отмены: /cancel",
                    chat_id=self.owner_id,
                    reply_markup=build_back_keyboard("adm:menu"),
                )
                return
            target_id = target_hint
            term = parts[0].lower()
        else:
            if len(parts) != 2:
                await self._send_text(
                    "❌ Отправьте: <code>ID ДНИ</code> или <code>ID forever</code>.\n"
                    "Например: <code>123456789 7</code>\n\nДля отмены: /cancel",
                    chat_id=self.owner_id,
                    reply_markup=build_back_keyboard("adm:menu"),
                )
                return
            target_id = parse_telegram_user_id(parts[0])
            term = parts[1].lower()
            if target_id is None:
                await self._send_text(
                    "❌ Некорректный ID. Отправьте положительное число цифрами.\n\n"
                    "Для отмены: /cancel",
                    chat_id=self.owner_id,
                )
                return
        if term in {"forever", "навсегда", "inf", "∞"}:
            forever = True
            days = 0
            title = "Навсегда"
        elif term.isdigit() and 0 < int(term) <= 3650:
            forever = False
            days = int(term)
            title = f"{days} дн."
        else:
            await self._send_text(
                "❌ Срок: целое число дней от 1 до 3650 или <code>forever</code>.\n\n"
                "Для отмены: /cancel",
                chat_id=self.owner_id,
                reply_markup=build_back_keyboard("adm:menu"),
            )
            return
        paid_until, lifetime = await self.db.grant_subscription(
            user_id=target_id,
            plan_id="forever" if forever else f"adm_days_{days}",
            days=days,
            forever=forever,
        )
        self._expired_notified_at.pop(target_id, None)
        status_line = format_subscription_line(
            target_id,
            paid_until,
            owner_id=self.owner_id,
            lifetime=lifetime,
        )
        logger.info(
            "Админ %s выдал подписку вручную: user=%s days=%s forever=%s lifetime=%s paid_until=%s",
            self.owner_id,
            target_id,
            days,
            forever,
            lifetime,
            paid_until,
        )
        details = f"📦 Тариф: <b>{html.escape(title)}</b>\n{status_line}"
        notified = await self._send_text(
            "🎁 <b>Вам активирована подписка!</b>\n\n"
            f"{details}\n\n"
            "Уведомления об удалённых и изменённых сообщениях уже работают.",
            chat_id=target_id,
            reply_markup=self._main_keyboard(target_id),
        )
        admin_text = (
            "✅ <b>Подписка начислена</b>\n\n"
            f"👤 ID: <code>{target_id}</code>\n"
            f"{details}"
        )
        if not notified:
            admin_text += (
                "\n\n⚠️ <i>Уведомление пользователю не отправлено: "
                "возможно, он ещё не запускал бота.</i>"
            )
        await self._send_text(
            admin_text,
            chat_id=self.owner_id,
            reply_markup=self._main_keyboard(self.owner_id),
        )

    async def _send_admin_user_card(self, target_id: int, chat_id: int) -> None:
        info = await self.db.get_user_admin_info(target_id)
        await self._send_text(
            format_admin_user_info(target_id, info, owner_id=self.owner_id),
            chat_id=chat_id,
            reply_markup=build_admin_user_keyboard(target_id, info),
        )

    async def _redeem_promo_code(self, user_id: int, raw_code: str | None) -> None:
        self._awaiting_promo_for.discard(user_id)
        code = normalize_promo_code(raw_code)
        status, paid_until, lifetime, days = await self.db.redeem_promo_code(
            code, user_id
        )
        if status == "ok":
            self._expired_notified_at.pop(user_id, None)
            status_line = format_subscription_line(
                user_id,
                paid_until,
                owner_id=self.owner_id,
                lifetime=lifetime,
            )
            bonus = "Навсегда" if lifetime else f"+{days} дн."
            logger.info(
                "Промокод %s активирован: user=%s days=%s lifetime=%s",
                code,
                user_id,
                days,
                lifetime,
            )
            await self._send_text(
                "🎟 <b>Промокод активирован!</b>\n\n"
                f"Бонус: <b>{bonus}</b>\n"
                f"{status_line}",
                chat_id=user_id,
                reply_markup=self._main_keyboard(user_id),
            )
            return
        if status == "already":
            text = "Этот промокод уже использован вами."
        elif status == "exhausted":
            text = "Лимит активаций этого промокода исчерпан."
        else:
            text = "Промокод не найден."
        await self._send_text(
            text,
            chat_id=user_id,
            reply_markup=self._main_keyboard(user_id),
        )

    async def handle_cancel_command(self, message: Message) -> None:
        if message.from_user is None:
            return
        user_id = message.from_user.id
        cancelled_grant = (
            user_id == self.owner_id and self._awaiting_grant_for == self.owner_id
        )
        cancelled_delete = (
            user_id == self.owner_id and self._awaiting_delete_for == self.owner_id
        )
        cancelled_search = (
            user_id == self.owner_id and self._awaiting_search_for == self.owner_id
        )
        cancelled_days = (
            user_id == self.owner_id and self._awaiting_days_for == self.owner_id
        )
        cancelled_promo = user_id in self._awaiting_promo_for
        self._reset_awaiting_state(user_id)
        if cancelled_grant:
            await self._send_text("❌ Выдача подписки отменена.", chat_id=user_id)
        elif cancelled_delete:
            await self._send_text("❌ Удаление из БД отменено.", chat_id=user_id)
        elif cancelled_search:
            await self._send_text("❌ Поиск отменён.", chat_id=user_id)
        elif cancelled_days:
            await self._send_text("❌ Выдача дней отменена.", chat_id=user_id)
        elif cancelled_promo:
            await self._send_text("❌ Ввод промокода отменён.", chat_id=user_id)

    async def handle_paysupport_command(self, message: Message) -> None:
        if message.from_user is None:
            return
        self._reset_awaiting_state(message.from_user.id)
        await self._send_text(
            format_support(self.owner_id),
            chat_id=message.from_user.id,
            reply_markup=build_back_keyboard("menu:main"),
        )

    async def handle_terms_command(self, message: Message) -> None:
        if message.from_user is None:
            return
        self._reset_awaiting_state(message.from_user.id)
        await self._send_text(
            format_terms(),
            chat_id=message.from_user.id,
            reply_markup=build_back_keyboard("menu:main"),
        )

    def _reset_awaiting_state(self, user_id: int) -> None:
        self._awaiting_promo_for.discard(user_id)
        if user_id == self.owner_id:
            self._awaiting_grant_for = None
            self._awaiting_delete_for = None
            self._awaiting_search_for = None
            self._awaiting_days_for = None
            self._awaiting_days_target = None

    async def handle_refund_command(self, message: Message) -> None:
        """/refund <charge_id> — admin refunds a Stars payment via Telegram."""
        if message.from_user is None or message.from_user.id != self.owner_id:
            return
        self._reset_awaiting_state(self.owner_id)
        parts = (message.text or "").split(maxsplit=1)
        charge_id = parts[1].strip() if len(parts) > 1 else ""
        if not charge_id:
            await self._send_text(
                "💫 <b>Возврат Stars</b>\n\n"
                "Использование: <code>/refund CHARGE_ID</code>",
                chat_id=self.owner_id,
            )
            return
        payment = await self.db.get_payment(charge_id)
        if payment is None:
            await self._send_text(
                "❌ Платёж с таким charge_id не найден.",
                chat_id=self.owner_id,
            )
            return
        if payment.get("refunded_at"):
            await self._send_text(
                "ℹ️ Этот платёж уже возвращён.",
                chat_id=self.owner_id,
            )
            return
        try:
            refunded = await self.bot.refund_star_payment(
                user_id=int(payment["user_id"]),
                telegram_payment_charge_id=charge_id,
            )
        except Exception:
            logger.exception("Не удалось вернуть платёж %s", charge_id)
            await self._send_text(
                "❌ Telegram не принял возврат. Подробности в логах.",
                chat_id=self.owner_id,
            )
            return
        if not refunded:
            await self._send_text(
                "❌ Telegram не подтвердил возврат.",
                chat_id=self.owner_id,
            )
            return
        await self.db.mark_payment_refunded(charge_id)
        buyer_id = int(payment["user_id"])
        stars = int(payment["stars"])
        logger.info(
            "Возврат Stars: charge=%s user=%s stars=%s",
            charge_id,
            buyer_id,
            stars,
        )
        await self._send_text(
            "✅ <b>Возврат выполнен</b>\n\n"
            f"Платёж: <code>{html.escape(charge_id)}</code>\n"
            f"👤 Пользователь: <code>{buyer_id}</code>\n"
            f"⭐ Сумма: {stars} Stars\n\n"
            "Подписка автоматически не отменяется — при необходимости измените её вручную.",
            chat_id=self.owner_id,
        )
        await self._send_text(
            "💫 <b>Возврат Stars выполнен</b>\n\n"
            f"Платёж <code>{html.escape(charge_id)}</code> возвращён: {stars} ⭐",
            chat_id=buyer_id,
        )

    async def handle_promo_command(self, message: Message) -> None:
        """/promo CODE DAYS|forever [USES] — admin creates a promo code."""
        if message.from_user is None or message.from_user.id != self.owner_id:
            return
        self._reset_awaiting_state(self.owner_id)
        parts = (message.text or "").split()
        if len(parts) < 3:
            await self._send_text(
                "🎟 <b>Промокоды</b>\n\n"
                "Создать промокод:\n"
                "<code>/promo КОД СРОК [ЛИМИТ]</code>\n\n"
                "Примеры:\n"
                "<code>/promo SAFE7 7</code> — 7 дней, без лимита\n"
                "<code>/promo SAFE30 30 10</code> — 30 дней, 10 активаций\n"
                "<code>/promo FOREVER forever 1</code> — навсегда, 1 активация",
                chat_id=self.owner_id,
            )
            return
        code = normalize_promo_code(parts[1])
        if (
            not code
            or len(code) > 32
            or not all(ch.isalnum() or ch in "_-" for ch in code)
        ):
            await self._send_text(
                "❌ Код должен состоять из 1–32 букв, цифр, _ или -.",
                chat_id=self.owner_id,
            )
            return
        term = parts[2].lower()
        lifetime = term in {"forever", "навсегда", "inf", "∞"}
        days = 0
        if not lifetime:
            days_raw = term[:-1] if term.endswith("d") else term
            if not days_raw.isdigit() or int(days_raw) <= 0:
                await self._send_text(
                    "❌ Срок: число дней (например 7) или forever.",
                    chat_id=self.owner_id,
                )
                return
            days = int(days_raw)
            if days > 3650:
                await self._send_text(
                    "❌ Слишком большой срок (максимум 3650 дней).",
                    chat_id=self.owner_id,
                )
                return
        max_uses = 0
        if len(parts) >= 4:
            if not parts[3].isdigit():
                await self._send_text(
                    "❌ Лимит активаций: целое число (0 — без лимита).",
                    chat_id=self.owner_id,
                )
                return
            max_uses = int(parts[3])
        await self.db.create_promo_code(
            code=code,
            days=days,
            lifetime=lifetime,
            max_uses=max_uses,
        )
        term_title = "Навсегда" if lifetime else f"{days} дн."
        limit_title = "без ограничений" if max_uses == 0 else str(max_uses)
        await self._send_text(
            f"✅ Промокод <code>{html.escape(code)}</code> создан.\n"
            f"Срок: <b>{term_title}</b>\n"
            f"Лимит активаций: <b>{limit_title}</b>",
            chat_id=self.owner_id,
        )

    async def _edit_or_send(
        self,
        callback: CallbackQuery,
        text: str,
        reply_markup: InlineKeyboardMarkup,
    ) -> None:
        message = callback.message
        if message is not None:
            try:
                await self.bot.edit_message_text(
                    chat_id=message.chat.id,
                    message_id=message.message_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=reply_markup,
                )
                return
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    return
                logger.warning("Не удалось изменить сообщение меню, отправляю новое")
            except Exception:
                logger.warning("Не удалось изменить сообщение меню, отправляю новое")
        await self._send_text(
            text,
            chat_id=callback.from_user.id,
            reply_markup=reply_markup,
        )

    async def handle_callback_query(self, callback: CallbackQuery) -> None:
        data = callback.data or ""
        user_id = callback.from_user.id
        self._reset_awaiting_state(user_id)

        if data == "sub:menu":
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_payment_method_menu(),
                build_payment_method_keyboard(),
            )
            return

        if data == "sub:stars":
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_subscription_menu(),
                build_subscription_keyboard(),
            )
            return

        if data == "sub:back":
            await callback.answer()
            self._awaiting_promo_for.discard(user_id)
            await self._edit_or_send(
                callback,
                format_main_menu(await self._main_menu_status(user_id)),
                self._main_keyboard(user_id),
            )
            return

        if data.startswith("sub:buy:"):
            plan = SUBSCRIPTION_PLANS.get(data.split(":", 2)[2])
            if plan is None:
                await callback.answer("Тариф не найден. Откройте меню заново.", show_alert=True)
                return
            await callback.answer()
            await self._send_invoice(user_id, plan)
            return

        await callback.answer()

    async def handle_menu_callback(self, callback: CallbackQuery) -> None:
        """Handle main menu buttons, free days, profile, support and media info."""
        data = callback.data or ""
        user_id = callback.from_user.id
        # Any menu navigation cancels a pending "send ID/code" input.
        self._reset_awaiting_state(user_id)

        if data == "menu:main":
            self._reset_awaiting_state(user_id)
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_main_menu(await self._main_menu_status(user_id)),
                self._main_keyboard(user_id),
            )
            return

        if data == "free:menu":
            await callback.answer()
            referral_link = self._referral_link(user_id)
            await self._edit_or_send(
                callback,
                format_free_days(referral_link),
                build_free_days_keyboard(referral_link),
            )
            return

        if data == "profile:menu":
            self._awaiting_promo_for.discard(user_id)
            if user_id == self.owner_id:
                self._awaiting_grant_for = None
                self._awaiting_delete_for = None
            await callback.answer()
            stats = await self.db.get_owner_stats(user_id)
            await self._edit_or_send(
                callback,
                format_profile(
                    user_id,
                    await self._profile_status(user_id),
                    saved_messages=stats["saved_messages"],
                    saved_media=stats["saved_media"],
                ),
                build_profile_keyboard(),
            )
            return

        if data == "profile:promo":
            self._awaiting_promo_for.add(user_id)
            if user_id == self.owner_id:
                self._awaiting_grant_for = None
                self._awaiting_delete_for = None
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_profile_promo_prompt(),
                build_back_keyboard("profile:menu"),
            )
            return

        chats_page = parse_owner_chats_page(data)
        if chats_page is not None:
            await callback.answer()
            chats = await self.db.get_owner_chats(user_id)
            total_chats = len(chats)
            total_pages = max(
                1,
                (total_chats + OWNER_CHATS_PAGE_SIZE - 1) // OWNER_CHATS_PAGE_SIZE,
            )
            page = min(chats_page, total_pages - 1)
            start = page * OWNER_CHATS_PAGE_SIZE
            page_chats = chats[start : start + OWNER_CHATS_PAGE_SIZE]
            await self._edit_or_send(
                callback,
                format_owner_chats_list(
                    page_chats,
                    total_chats=total_chats,
                    page=page,
                    total_pages=total_pages,
                ),
                build_owner_chats_keyboard(
                    page_chats, page=page, total_pages=total_pages,
                ),
            )
            return

        chat_payload = parse_owner_chat_payload(data)
        if chat_payload is not None:
            chat_id, requested_page = chat_payload
            await callback.answer()
            rows, total = await self.db.get_owner_chat_messages_page(
                user_id,
                chat_id,
                limit=OWNER_CHAT_MESSAGES_PAGE_SIZE,
                offset=requested_page * OWNER_CHAT_MESSAGES_PAGE_SIZE,
            )
            total_pages = max(
                1,
                (total + OWNER_CHAT_MESSAGES_PAGE_SIZE - 1)
                // OWNER_CHAT_MESSAGES_PAGE_SIZE,
            )
            page = min(requested_page, total_pages - 1)
            if page != requested_page and total:
                rows, total = await self.db.get_owner_chat_messages_page(
                    user_id,
                    chat_id,
                    limit=OWNER_CHAT_MESSAGES_PAGE_SIZE,
                    offset=page * OWNER_CHAT_MESSAGES_PAGE_SIZE,
                )
            peer_name = ""
            if total:
                for chat in await self.db.get_owner_chats(user_id):
                    if int(chat["chat_id"]) == chat_id:
                        peer_name = str(chat.get("peer_name") or "")
                        break
            await self._edit_or_send(
                callback,
                format_owner_chat_messages(
                    chat_id,
                    peer_name=peer_name,
                    rows=rows,
                    total=total,
                    page=page,
                    total_pages=total_pages,
                    owner_id=user_id,
                ),
                build_owner_chat_keyboard(chat_id, page=page, total_pages=total_pages),
            )
            return

        if data == "profile:wipe":
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_profile_wipe_confirm(),
                build_profile_wipe_keyboard(),
            )
            return

        if data == "profile:wipe_confirm":
            await callback.answer()
            deleted = await self.db.delete_owner_messages(user_id)
            await self._edit_or_send(
                callback,
                format_profile_wipe_done(deleted),
                build_back_keyboard("profile:menu"),
            )
            return

        if data == "support:menu":
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_support(self.owner_id),
                build_back_keyboard("menu:main"),
            )
            return

        if data == "media:info":
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_media_info(),
                build_back_keyboard("menu:main"),
            )
            return

        await callback.answer()

    async def handle_admin_callback(self, callback: CallbackQuery) -> None:
        """Admin-only buttons: panel, grant subscription, delete user by ID."""
        data = callback.data or ""
        if callback.from_user.id != self.owner_id:
            await callback.answer("Недоступно.", show_alert=True)
            return

        if data == "adm:stats":
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            stats = await self.db.get_admin_stats()
            await self._edit_or_send(
                callback,
                format_admin_stats(stats),
                build_back_keyboard("adm:menu"),
            )
            return

        if data == "adm:backup":
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            await self._edit_or_send(
                callback,
                "💾 <b>Бэкап БД</b>\n\nФормирую и отправляю файл…",
                build_back_keyboard("adm:menu"),
            )
            await self._send_backup(chat_id=self.owner_id)
            return

        if data == "adm:search":
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            await self._send_admin_search_prompt()
            return

        if data == "adm:days":
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            await self._send_admin_days_prompt(None)
            return

        users_page = parse_admin_users_page(data)
        if users_page is not None:
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            rows, total = await self.db.get_users_page(
                limit=ADMIN_USERS_PAGE_SIZE,
                offset=users_page * ADMIN_USERS_PAGE_SIZE,
            )
            total_pages = max(
                1,
                (total + ADMIN_USERS_PAGE_SIZE - 1) // ADMIN_USERS_PAGE_SIZE,
            )
            page = min(users_page, total_pages - 1)
            if page != users_page and total:
                rows, total = await self.db.get_users_page(
                    limit=ADMIN_USERS_PAGE_SIZE,
                    offset=page * ADMIN_USERS_PAGE_SIZE,
                )
            await self._edit_or_send(
                callback,
                format_admin_users_list(
                    rows,
                    total=total,
                    page=page,
                    total_pages=total_pages,
                    owner_id=self.owner_id,
                ),
                build_admin_users_keyboard(
                    rows, page=page, total_pages=total_pages
                ),
            )
            return

        payments_page = parse_admin_payments_page(data)
        if payments_page is not None:
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            rows, total = await self.db.get_payments_page(
                limit=ADMIN_PAYMENTS_PAGE_SIZE,
                offset=payments_page * ADMIN_PAYMENTS_PAGE_SIZE,
            )
            total_pages = max(
                1,
                (total + ADMIN_PAYMENTS_PAGE_SIZE - 1) // ADMIN_PAYMENTS_PAGE_SIZE,
            )
            page = min(payments_page, total_pages - 1)
            if page != payments_page and total:
                rows, total = await self.db.get_payments_page(
                    limit=ADMIN_PAYMENTS_PAGE_SIZE,
                    offset=page * ADMIN_PAYMENTS_PAGE_SIZE,
                )
            stats = await self.db.get_admin_stats()
            await self._edit_or_send(
                callback,
                format_admin_payments_list(
                    rows,
                    total=total,
                    page=page,
                    total_pages=total_pages,
                    stats=stats,
                ),
                build_admin_payments_keyboard(page=page, total_pages=total_pages),
            )
            return

        card_user_id = parse_admin_user_id(data)
        if card_user_id is not None:
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            info = await self.db.get_user_admin_info(card_user_id)
            await self._edit_or_send(
                callback,
                format_admin_user_card(
                    card_user_id, info, owner_id=self.owner_id
                ),
                build_admin_user_card_keyboard(card_user_id, info),
            )
            return

        grant_user_id = parse_admin_user_action(data, "grant_user")
        if grant_user_id is not None:
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            status_line = await self._subscription_line(grant_user_id)
            await self._edit_or_send(
                callback,
                format_admin_grant_menu(grant_user_id, status_line),
                build_admin_grant_keyboard(grant_user_id),
            )
            return

        days_user_id = parse_admin_user_action(data, "days_user")
        if days_user_id is not None:
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            await self._send_admin_days_prompt(days_user_id)
            return

        if data == "adm:menu":
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_admin_panel(),
                build_admin_panel_keyboard(),
            )
            return

        if data == "adm:grant":
            self._reset_awaiting_state(self.owner_id)
            self._awaiting_grant_for = self.owner_id
            await callback.answer()
            await self._edit_or_send(
                callback,
                "🛠 <b>Выдача подписки</b>\n\n"
                "Введите Telegram ID пользователя (только цифры).\n"
                "Например: <code>123456789</code>\n\n"
                "Для отмены: /cancel",
                build_back_keyboard("adm:menu"),
            )
            return

        if data == "adm:delete":
            self._reset_awaiting_state(self.owner_id)
            self._awaiting_delete_for = self.owner_id
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_admin_delete_prompt(),
                build_back_keyboard("adm:menu"),
            )
            return

        if data == "adm:cancel":
            self._reset_awaiting_state(self.owner_id)
            await callback.answer()
            await self._edit_or_send(
                callback,
                "❌ Выдача подписки отменена.",
                self._main_keyboard(self.owner_id),
            )
            return

        if data.startswith("adm:del_exe:"):
            parsed_delete = parse_admin_delete_payload(data)
            if parsed_delete is None:
                await callback.answer(
                    "Кнопка устарела. Откройте админ-панель заново.",
                    show_alert=True,
                )
                return
            mode, target_id = parsed_delete
            await callback.answer()
            self._reset_awaiting_state(self.owner_id)
            old_connection_ids = await self.db.get_owner_connection_ids(target_id)
            counts = await self.db.admin_delete_user(target_id, mode)
            if mode in {"reset", "all"}:
                self._expired_notified_at.pop(target_id, None)
            if mode == "all":
                for conn_id in old_connection_ids:
                    self._owner_cache.pop(conn_id, None)
            logger.info(
                "Админ %s удалил данные из БД: user=%s mode=%s counts=%s",
                self.owner_id,
                target_id,
                mode,
                counts,
            )
            await self._edit_or_send(
                callback,
                format_admin_delete_result(target_id, mode, counts),
                build_admin_delete_result_keyboard(),
            )
            return

        parsed = parse_admin_grant_payload(data)
        if parsed is None:
            await callback.answer(
                "Кнопка устарела. Откройте /grant заново.",
                show_alert=True,
            )
            return

        target_id, plan = parsed
        await callback.answer()
        paid_until, lifetime = await self.db.grant_subscription(
            user_id=target_id,
            plan_id=plan.id,
            days=plan.days,
            forever=plan.forever,
        )
        self._expired_notified_at.pop(target_id, None)
        status_line = format_subscription_line(
            target_id,
            paid_until,
            owner_id=self.owner_id,
            lifetime=lifetime,
        )
        logger.info(
            "Админ %s выдал подписку: user=%s plan=%s lifetime=%s paid_until=%s",
            self.owner_id,
            target_id,
            plan.id,
            lifetime,
            paid_until,
        )

        if lifetime:
            details = status_line
        else:
            details = (
                f"📦 Тариф: <b>{html.escape(plan.title)}</b>\n"
                f"{status_line}"
            )

        notified = await self._send_text(
            "🎁 <b>Вам активирована подписка!</b>\n\n"
            f"{details}\n\n"
            "Уведомления об удалённых и изменённых сообщениях уже работают.",
            chat_id=target_id,
            reply_markup=self._main_keyboard(target_id),
        )

        admin_text = (
            "✅ <b>Подписка начислена</b>\n\n"
            f"👤 ID: <code>{target_id}</code>\n"
            f"{details}"
        )
        if not notified:
            admin_text += (
                "\n\n⚠️ <i>Уведомление пользователю не отправлено: "
                "возможно, он ещё не запускал бота.</i>"
            )
        await self._edit_or_send(
            callback, admin_text, self._main_keyboard(self.owner_id)
        )

    async def _send_invoice(self, user_id: int, plan: SubscriptionPlan) -> None:
        payload = f"sub:{plan.id}:{user_id}"
        try:
            await self.bot.send_invoice(
                chat_id=user_id,
                title=f"Подписка на {plan.title}",
                description=f"Доступ к боту на {plan.title} ({plan.days} дн.).",
                payload=payload,
                provider_token="",
                currency=STARS_CURRENCY,
                prices=[LabeledPrice(label=plan.title, amount=plan.stars)],
            )
        except Exception:
            logger.exception("Не удалось выставить счёт на подписку для %s", user_id)

    async def handle_pre_checkout_query(self, query: PreCheckoutQuery) -> None:
        parsed = parse_subscription_payload(query.invoice_payload)
        valid = (
            parsed is not None
            and parsed[1] == query.from_user.id
            and query.currency == STARS_CURRENCY
            and query.total_amount == parsed[0].stars
        )
        if not valid:
            logger.warning(
                "Отклонён pre_checkout_query от %s: payload=%s currency=%s amount=%s",
                query.from_user.id,
                query.invoice_payload,
                query.currency,
                query.total_amount,
            )
            await self.bot.answer_pre_checkout_query(
                query.id,
                ok=False,
                error_message="Тариф устарел. Вернитесь в меню и выберите тариф заново.",
            )
            return
        await self.bot.answer_pre_checkout_query(query.id, ok=True)

    async def handle_successful_payment(self, message: Message) -> None:
        payment = message.successful_payment
        if payment is None or message.from_user is None:
            return
        user_id = message.from_user.id
        parsed = parse_subscription_payload(payment.invoice_payload)
        if parsed is None or parsed[1] != user_id or payment.currency != STARS_CURRENCY:
            logger.warning(
                "Неожиданный платёж от %s: payload=%s currency=%s amount=%s",
                user_id,
                payment.invoice_payload,
                payment.currency,
                payment.total_amount,
            )
            return
        plan = parsed[0]
        if payment.total_amount != plan.stars:
            logger.warning(
                "Сумма платежа не совпадает с тарифом: user=%s plan=%s amount=%s expected=%s",
                user_id,
                plan.id,
                payment.total_amount,
                plan.stars,
            )
            return

        charge_id = payment.telegram_payment_charge_id or f"payload:{payment.invoice_payload}"
        paid_until, credited = await self.db.add_subscription_payment(
            user_id=user_id,
            plan_id=plan.id,
            stars=plan.stars,
            days=plan.days,
            charge_id=charge_id,
        )
        if not credited:
            logger.info("Повторный платёж %s для %s — повторно не начисляю", charge_id, user_id)
            return

        self._expired_notified_at.pop(user_id, None)
        logger.info(
            "Оплачена подписка: user=%s plan=%s stars=%s paid_until=%s charge=%s",
            user_id,
            plan.id,
            plan.stars,
            paid_until,
            charge_id,
        )
        status_line = await self._subscription_line(user_id)
        await self._send_text(
            "✅ <b>Оплата прошла!</b>\n\n"
            f"Тариф: <b>{html.escape(plan.title)}</b> — {plan.stars} ⭐\n"
            f"{status_line}\n\n"
            "Спасибо! Уведомления уже работают.",
            chat_id=user_id,
            reply_markup=self._main_keyboard(user_id),
        )
        if user_id != self.owner_id:
            username = (
                f"@{message.from_user.username}"
                if message.from_user.username
                else f"id {user_id}"
            )
            admin_text = (
                "💰 <b>Новый платёж</b>\n\n"
                f"👤 {html.escape(username)}\n"
                f"📦 {html.escape(plan.title)} — {plan.stars} ⭐\n"
                f"{status_line}"
            )
            balance_line = await self._star_balance_line()
            if balance_line:
                admin_text += f"\n{balance_line}\n<i>Stars уже зачислены на ваш баланс в Telegram.</i>"
            await self._send_text(admin_text, chat_id=self.owner_id)

    async def handle_business_connection(self, connection: BusinessConnection) -> None:
        previous = await self.db.get_connection(connection.id)
        await self.db.save_connection(connection)
        await self._remember_user_profile(connection.user)
        owner_chat = connection.user_chat_id or connection.user.id
        self._owner_cache[connection.id] = (connection.user.id, owner_chat)
        logger.info(
            "Business connection %s: user=%s chat=%s enabled=%s",
            connection.id,
            connection.user.id,
            owner_chat,
            connection.is_enabled,
        )
        if connection.user.id != self.owner_id:
            logger.info(
                "Подключён дополнительный владелец %s — уведомления пойдут в его ЛС %s",
                connection.user.id,
                owner_chat,
            )

        # Greet the owner only when the connection becomes enabled (first time
        # or after being disabled), not on every repeated connection update.
        was_enabled = bool(previous and previous.get("is_enabled"))
        if connection.is_enabled and not was_enabled:
            line = await self._subscription_line(connection.user.id)
            await self._send_text(
                format_welcome(line),
                chat_id=owner_chat,
                reply_markup=self._main_keyboard(connection.user.id),
            )

    async def handle_business_message(self, message: Message) -> None:
        owner_user, owner_chat = await self._resolve_owner(message.business_connection_id)
        record = parse_message(message, owner_user)
        await self.db.upsert_message(record)
        await self._remember_profiles(record, owner_user)
        if self.log_channel_id is not None:
            await self.forward_business_message_to_channel(record, owner_user)
        reply = message.reply_to_message
        if record.msg_type in MEDIA_TYPES or reply is not None:
            logger.info(
                "Business-сообщение: chat=%s id=%s type=%s owner=%s reply_to=%s reply_protected=%s",
                record.chat_id,
                record.message_id,
                record.msg_type,
                record.is_owner,
                reply.message_id if reply is not None else None,
                bool(getattr(reply, "has_protected_content", False))
                if reply is not None
                else False,
            )
        else:
            logger.debug(
                "Сохранено сообщение chat=%s message=%s type=%s owner=%s",
                record.chat_id,
                record.message_id,
                record.msg_type,
                record.is_owner,
            )

        # Owner replied to a message: if the replied media is disappearing
        # (view-once), forward the file to the owner DM.
        if record.is_owner and message.reply_to_message is not None:
            await self.forward_replied_media(message, record, owner_user, owner_chat)

    async def forward_business_message_to_channel(
        self,
        record: ParsedMessage,
        owner_user: int,
        *,
        owner_profile: dict[str, Any] | None = None,
        peer_profile: dict[str, Any] | None = None,
    ) -> bool:
        """Post a copy of a business message to the configured log channel.

        Messages are sent by the bot, so it must be an administrator of the
        supergroup/channel with permission to send messages (and media).
        Errors are logged and never interrupt saving the message.
        """
        channel_id = self.log_channel_id
        if channel_id is None:
            return False
        if owner_profile is None:
            owner_profile = await self._safe_get_profile(owner_user)
        if peer_profile is None:
            peer_profile = await self._safe_get_profile(record.chat_id)
        header = format_channel_message_header(
            record,
            owner_user,
            owner_profile=owner_profile,
            peer_profile=peer_profile,
        )
        keyboard = build_log_record_keyboard(owner_user, record.chat_id)
        content = str(record.text or "").strip()
        if record.msg_type in MEDIA_TYPES and record.file_id:
            caption_tail = (
                escape_clip(content, _caption_body_limit(header))
                if content else ""
            )
            caption = header + ("\n\n" + caption_tail if caption_tail else "")
            return await self.send_media_with_fallback(
                record.msg_type,
                record.file_id,
                caption,
                chat_id=channel_id,
                missing_note="В сообщении нет file_id.",
                failure_note="Не удалось переслать медиа в канал.",
                reply_markup=keyboard,
            )
        if content:
            body = escape_clip(content, 3000)
        else:
            body = f"<i>[{html.escape(record.msg_type)}]</i>"
        return await self._send_text(
            f"{header}\n\n{body}",
            chat_id=channel_id,
            reply_markup=keyboard,
        )

    async def copy_saved_message_to_chat(
        self,
        owner_user: int,
        chat_id: int,
        message_id: int,
        target_chat_id: int,
        *,
        row: dict[str, Any] | None = None,
    ) -> bool:
        """Copy one saved message into the current chat without notification.

        The bot sends a regular message (not a forward), so the peer never
        gets a notification. ``@`` in the copied text is neutralized with a
        zero-width space so group members are not pinged via mentions.
        """
        if row is None:
            row = await self.db.get_owner_chat_message(owner_user, chat_id, message_id)
        if row is None:
            return False
        record = parsed_from_row(row, owner_user)
        owner_profile = await self._safe_get_profile(owner_user)
        peer_profile = await self._safe_get_profile(chat_id)
        header = format_saved_message_header(
            record,
            owner_user,
            owner_profile=owner_profile,
            peer_profile=peer_profile,
        )
        keyboard = build_log_record_keyboard(owner_user, chat_id)
        content = str(record.text or "").strip()
        safe_content = neutralize_mentions(content)
        if record.msg_type in MEDIA_TYPES and record.file_id:
            caption_tail = (
                escape_clip(safe_content, _caption_body_limit(header))
                if safe_content else ""
            )
            caption = header + ("\n\n" + caption_tail if caption_tail else "")
            return await self.send_media_with_fallback(
                record.msg_type,
                record.file_id,
                caption,
                chat_id=target_chat_id,
                missing_note="В сообщении нет file_id.",
                failure_note="Не удалось переслать сохранённое медиа.",
                disable_notification=True,
                reply_markup=keyboard,
            )
        if safe_content:
            body = escape_clip(safe_content, 3000)
        else:
            body = f"<i>[{html.escape(record.msg_type)}]</i>"
        return await self._send_text(
            f"{header}\n\n{body}",
            chat_id=target_chat_id,
            reply_markup=keyboard,
            disable_notification=True,
        )

    async def forward_replied_media(
        self,
        message: Message,
        parsed: ParsedMessage,
        owner_user: int,
        owner_chat: int,
    ) -> None:
        replied = message.reply_to_message
        if replied is None:
            return

        # Self-destructing (view-once) media may not arrive as a separate
        # business_message. Save the replied message now so it is archived too.
        replied_record = parse_message(replied, owner_user)
        stored = await self.db.get_message(
            replied_record.chat_id, replied_record.message_id
        )
        if stored is None:
            await self.db.upsert_message(replied_record)

        if not await self._has_access(owner_user):
            await self._notify_subscription_required(owner_user, owner_chat)
            return

        msg_type, file_id, text = extract_content(replied)
        _, sender_name, _ = extract_sender(replied, owner_user)

        # If Telegram did not include the media in reply_to_message (e.g. it has
        # already disappeared), fall back to the copy stored in SQLite.
        if msg_type not in REPLY_FORWARD_TYPES or not file_id:
            row = stored or await self.db.get_message(
                parsed.chat_id, replied.message_id
            )
            if row is None:
                return
            if row.get("msg_type") not in REPLY_FORWARD_TYPES or not row.get("file_id"):
                return
            msg_type = str(row["msg_type"])
            file_id = str(row["file_id"])
            text = str(row.get("text") or "")
            sender_name = str(row.get("sender_name") or sender_name)

        # Telegram marks self-destructing (view-once) messages with
        # has_protected_content=True. They are not delivered as separate
        # business_message updates, so they are absent from our DB as well.
        # Voice notes in particular can be accepted by sendVoice even when
        # their file_id belongs to a self-destructing file, so the old silent
        # probe-and-delete trick could swallow a one-time voice message.
        reply_protected = bool(getattr(replied, "has_protected_content", False))
        is_disappearing = reply_protected or (
            stored is None and msg_type == "voice"
        )
        logger.info(
            "Ответ владельца на сообщение %s: type=%s file_id=%s protected=%s stored=%s disappearing=%s",
            replied.message_id,
            msg_type,
            bool(file_id),
            reply_protected,
            stored is not None,
            is_disappearing,
        )

        caption = format_reply_media_caption(msg_type, sender_name, text)
        if is_disappearing:
            logger.info(
                "Исчезающее медиа %s (message_id=%s) — пересылаю файл в ЛС",
                msg_type,
                replied.message_id,
            )
            await self.send_media_with_fallback(
                msg_type,
                file_id,
                caption,
                chat_id=owner_chat,
                missing_note="В сообщении, на которое вы ответили, нет file_id.",
                failure_note="Не удалось переслать файл из сообщения, на которое вы ответили.",
            )
            return

        # Owner replied to regular media. Only disappearing (view-once) media
        # should be forwarded. Regular media can be re-sent by file_id, while
        # self-destructing/expired media is rejected by Telegram
        # ("SelfDestructingPhoto", "FILE_REFERENCE_EXPIRED", ...).
        # Probe silently: a reusable file is deleted right away and not reported.
        try:
            probe = await self._send_media_file(
                msg_type,
                file_id,
                None,
                chat_id=owner_chat,
                disable_notification=True,
            )
        except TelegramBadRequest as exc:
            if not self._should_retry_via_download(exc):
                logger.exception(
                    "Владелец ответил на %s (message_id=%s), но отправить его не удалось",
                    msg_type,
                    replied.message_id,
                )
                return
            logger.info(
                "Исчезающее медиа %s (message_id=%s) — пересылаю файл в ЛС",
                msg_type,
                replied.message_id,
            )
            await self.send_media_with_fallback(
                msg_type,
                file_id,
                caption,
                chat_id=owner_chat,
                missing_note="В сообщении, на которое вы ответили, нет file_id.",
                failure_note="Не удалось переслать файл из сообщения, на которое вы ответили.",
            )
            return
        except Exception:
            logger.exception(
                "Не удалось проверить медиа %s (message_id=%s) при ответе владельца",
                msg_type,
                replied.message_id,
            )
            return

        probe_id = getattr(probe, "message_id", None)
        if probe_id is not None:
            try:
                await self.bot.delete_message(chat_id=owner_chat, message_id=probe_id)
            except Exception:
                logger.warning(
                    "Не удалось удалить пробное медиа message_id=%s в чате %s",
                    probe_id,
                    owner_chat,
                )
        logger.debug(
            "Медиа %s (message_id=%s) обычное (не исчезающее) — не пересылаю",
            msg_type,
            replied.message_id,
        )

    async def handle_edited_business_message(self, message: Message) -> None:
        owner_user, owner_chat = await self._resolve_owner(message.business_connection_id)
        record = parse_message(message, owner_user)
        old = await self.db.get_message(record.chat_id, record.message_id)

        # Always keep the stored copy up to date (including owner's own edits).
        await self.db.upsert_message(record)
        await self._remember_profiles(record, owner_user)

        if record.is_owner:
            logger.debug(
                "Обновлено исходящее сообщение chat=%s message=%s (без уведомления)",
                record.chat_id,
                record.message_id,
            )
            return

        # Ignore edit updates that did not actually change the stored content.
        if old is not None:
            old_signature = (
                old.get("msg_type"),
                old.get("text") or "",
                old.get("file_id") or None,
            )
            new_signature = (record.msg_type, record.text or "", record.file_id or None)
            if old_signature == new_signature:
                return

        if not await self._has_access(owner_user):
            await self._notify_subscription_required(owner_user, owner_chat)
            return

        notification = format_edit_notification(record, old)
        await self._send_text(notification, chat_id=owner_chat)

    async def handle_deleted_business_messages(self, deleted: BusinessMessagesDeleted) -> None:
        chat_id = deleted.chat.id
        owner_user, owner_chat = await self._resolve_owner(deleted.business_connection_id)
        # Include all connection IDs of this owner: after reconnecting Telegram
        # Business the connection ID changes, while messages saved earlier keep
        # the old connection ID.
        connection_ids = await self.db.get_owner_connection_ids(owner_user)
        conn_id = deleted.business_connection_id
        if conn_id and conn_id not in connection_ids:
            connection_ids.append(conn_id)
        rows = await self.db.claim_deleted(chat_id, deleted.message_ids, connection_ids or None)
        if not rows:
            logger.info(
                "Удаление chat=%s ids=%s conn=%s owner=%s: записей для обработки нет "
                "(возможно, сообщение отправлено до запуска бота — содержимое недоступно)",
                chat_id,
                list(deleted.message_ids),
                conn_id,
                owner_chat,
            )
            return

        # "Свои удаления" — удаления сообщений, отправленных владельцем, не уведомляют.
        # is_owner в БД мог быть посчитан против OWNER_ID из .env до того, как
        # подключение друга было распознано, поэтому пересчитываем его по
        # фактическому владельцу этого business_connection_id.
        to_notify: list[dict[str, Any]] = []
        for row in rows:
            stored_owner = bool(row.get("is_owner"))
            sender_id = int(row.get("sender_id") or 0)
            if sender_id == owner_user:
                is_owner = True
            elif sender_id == self.owner_id and owner_user != self.owner_id:
                is_owner = False
            else:
                is_owner = stored_owner
            if not is_owner:
                to_notify.append(row)

        logger.info(
            "Удаление chat=%s ids=%s conn=%s owner=%s: найдено=%s, к уведомлению=%s",
            chat_id,
            list(deleted.message_ids),
            deleted.business_connection_id,
            owner_chat,
            len(rows),
            len(to_notify),
        )
        if not to_notify:
            logger.info(
                "Удаление chat=%s: только исходящие сообщения владельца, уведомление не нужно",
                chat_id,
            )
            return

        if not await self._has_access(owner_user):
            await self._notify_subscription_required(owner_user, owner_chat)
            return

        text_rows = [row for row in to_notify if row.get("msg_type") not in MEDIA_TYPES]
        media_rows = [row for row in to_notify if row.get("msg_type") in MEDIA_TYPES]

        # Several deleted text messages -> one numbered list.
        for notification in build_deleted_text_messages(text_rows):
            await self._send_text(notification, chat_id=owner_chat)

        # Deleted media -> caption + the file itself by file_id.
        for row in media_rows:
            caption = format_deleted_media_caption(row)
            await self.send_media_with_fallback(
                str(row["msg_type"]),
                row.get("file_id"),
                caption,
                chat_id=owner_chat,
            )

    async def handle_error(self, event: ErrorEvent) -> bool:
        exc = getattr(event, "exception", None)
        update = getattr(event, "update", None)
        logger.error(
            "Ошибка при обработке обновления update_id=%s: %s",
            getattr(update, "update_id", None),
            exc,
            exc_info=exc if isinstance(exc, BaseException) else None,
        )
        # Alert the owner about unexpected errors, at most once per minute.
        # Brief polling conflicts during Render deploys are expected and skipped.
        if exc is not None and not isinstance(exc, TelegramConflictError):
            now = int(time.time())
            if now - self._last_error_alert_at >= ERROR_ALERT_INTERVAL:
                self._last_error_alert_at = now
                exc_text = f"{type(exc).__name__}: {exc}"
                await self._send_text(
                    "⚠️ <b>Ошибка в боте</b>\n\n"
                    f"<code>{escape_clip(exc_text, 500)}</code>\n"
                    f"update_id: <code>{getattr(update, 'update_id', None)}</code>\n\n"
                    "<i>Подробности — в логах Render.</i>",
                    chat_id=self.owner_id,
                )
        return True


# ---------------------------------------------------------------------------
# Background jobs: expiry reminders and old-message retention
# ---------------------------------------------------------------------------


async def notify_expiring_subscriptions(
    service: BusinessLogger, *, now: int | None = None
) -> int:
    """Notify users whose timed subscription ends within the next 24 hours.

    Each user is reminded once per paid period: ``expiry_notified_for`` stores
    the ``paid_until`` value that was already announced, so renewals (with a
    new ``paid_until``) trigger a fresh reminder near the new end date.
    """
    timestamp = int(time.time()) if now is None else now
    rows = await service.db.get_expiring_subscriptions(now=timestamp)
    sent = 0
    for row in rows:
        user_id = int(row["user_id"])
        paid_until = int(row["paid_until"])
        text = format_subscription_expiring(user_id, paid_until, now=timestamp)
        ok = await service._send_text(
            text,
            chat_id=user_id,
            reply_markup=service._main_keyboard(user_id),
        )
        await service.db.mark_expiry_notified(user_id, paid_until)
        if ok:
            sent += 1
            logger.info(
                "Напоминание об окончании подписки: user=%s paid_until=%s",
                user_id,
                paid_until,
            )
    return sent


async def expiry_reminder_loop(
    service: BusinessLogger, interval: float = BACKGROUND_CHECK_INTERVAL
) -> None:
    while True:
        try:
            await notify_expiring_subscriptions(service)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка проверки истекающих подписок")
        await asyncio.sleep(interval)


async def run_message_retention_once(
    db: Database,
    days: int,
    *,
    now: int | None = None,
) -> int:
    """Delete saved messages older than ``days`` days; 0 disables cleanup."""
    if days <= 0:
        return 0
    timestamp = int(time.time()) if now is None else now
    cutoff = timestamp - days * 86400
    deleted = await db.delete_old_messages(cutoff)
    if deleted:
        logger.info(
            "Очистка старых сообщений: удалено %s записей старше %s дн.",
            deleted,
            days,
        )
    return deleted


async def message_retention_loop(
    db: Database,
    days: int,
    interval: float = MESSAGE_RETENTION_INTERVAL,
) -> None:
    while True:
        try:
            await run_message_retention_once(db, days)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка очистки старых сообщений")
        await asyncio.sleep(interval)


# ---------------------------------------------------------------------------
# Lightweight HTTP server for Render / UptimeRobot
# ---------------------------------------------------------------------------


async def health_handler(_: web.Request) -> web.Response:
    return web.Response(status=200, text="OK")


def create_health_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", health_handler)
    app.router.add_get("/health", health_handler)
    return app


async def start_health_server(port: int, host: str = "0.0.0.0") -> web.AppRunner:
    app = create_health_app()
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host=host, port=port)
    try:
        await site.start()
    except Exception:
        await runner.cleanup()
        raise
    logger.info("HTTP health-сервер слушает http://%s:%s/", host, port)
    return runner


# Render spins a free web service down after 15 minutes without inbound HTTP
# traffic. A request to the service's own public URL goes through Render's
# proxy and counts as inbound traffic, so the bot keeps itself awake.
SELF_PING_INTERVAL = 5 * 60


def resolve_self_ping_url() -> str | None:
    """URL to ping periodically, or ``None`` to disable self-ping."""
    explicit = (os.getenv("SELF_PING_URL") or "").strip()
    if explicit:
        return explicit
    base = (os.getenv("RENDER_EXTERNAL_URL") or "").strip().rstrip("/")
    if base:
        return f"{base}/health"
    return None


async def self_ping_loop(
    url: str,
    interval: float = SELF_PING_INTERVAL,
    on_failure: Any = None,
) -> None:
    timeout = aiohttp.ClientTimeout(total=30)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        while True:
            await asyncio.sleep(interval)
            try:
                async with session.get(url) as response:
                    logger.info("Self-ping %s -> HTTP %s", url, response.status)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Self-ping %s не удался: %s", url, exc)
                if on_failure is not None:
                    try:
                        await on_failure(
                            "⚠️ <b>Self-ping не удался</b>\n"
                            f"URL: <code>{escape_clip(url, 200)}</code>\n"
                            f"Ошибка: <code>{escape_clip(str(exc), 300)}</code>"
                        )
                    except Exception:
                        logger.exception("Не удалось отправить алерт о self-ping")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


async def main() -> None:
    configure_logging()

    try:
        settings = load_settings()
    except ValueError as exc:
        logger.error("Ошибка конфигурации: %s", exc)
        raise SystemExit(1) from exc

    try:
        bot = Bot(
            token=settings.bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
    except TokenValidationError as exc:
        logger.error("Некорректный BOT_TOKEN: проверьте значение из @BotFather (%s)", exc)
        raise SystemExit(1) from exc

    db = Database(
        settings.db_path,
        turso_url=settings.turso_database_url or None,
        turso_token=settings.turso_auth_token or None,
    )
    runner: web.AppRunner | None = None
    background_tasks: list[asyncio.Task[None]] = []

    try:
        await db.connect()
        runner = await start_health_server(settings.port)
        me = await bot.get_me()
        service = BusinessLogger(
            bot=bot,
            db=db,
            owner_id=settings.owner_id,
            bot_username=me.username or "",
            log_channel_id=settings.log_channel_id,
        )
        dispatcher = Dispatcher()
        dispatcher.include_router(service.router)

        self_ping_url = resolve_self_ping_url()
        if self_ping_url:
            background_tasks.append(
                asyncio.create_task(
                    self_ping_loop(
                        self_ping_url, on_failure=service.alert_owner
                    )
                )
            )
            logger.info(
                "Автопинг Render: %s каждые %s с",
                self_ping_url,
                SELF_PING_INTERVAL,
            )

        background_tasks.append(
            asyncio.create_task(expiry_reminder_loop(service))
        )
        if settings.message_retention_days > 0:
            background_tasks.append(
                asyncio.create_task(
                    message_retention_loop(db, settings.message_retention_days)
                )
            )
            logger.info(
                "Автоочистка сообщений: старше %s дн.",
                settings.message_retention_days,
            )
        else:
            logger.info("Автоочистка сообщений отключена (MESSAGE_RETENTION_DAYS=0)")
        if settings.log_channel_id is not None:
            logger.info("Логирование сообщений в канал: %s", settings.log_channel_id)

        logger.info(
            "Бот @%s (id=%s) запущен; OWNER_ID=%s; БД=%s",
            me.username or "?",
            me.id,
            settings.owner_id,
            db.label,
        )
        startup_lines = [
            "🚀 <b>Бот запущен</b>",
            f"Бот: @{escape_clip(me.username or '?', 64)}",
            f"БД: <code>{escape_clip(db.label, 200)}</code>",
        ]
        if settings.log_channel_id is not None:
            startup_lines.append(
                f"Канал логов: <code>{settings.log_channel_id}</code>"
            )
        if settings.message_retention_days > 0:
            startup_lines.append(
                f"Автоочистка сообщений: {settings.message_retention_days} дн."
            )
        else:
            startup_lines.append("Автоочистка сообщений: выключена")
        await service.alert_owner("\n".join(startup_lines))

        await dispatcher.start_polling(bot, allowed_updates=ALLOWED_UPDATES)
    finally:
        for task in background_tasks:
            task.cancel()
        for task in background_tasks:
            with suppress(asyncio.CancelledError):
                await task
        if runner is not None:
            await runner.cleanup()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Остановка бота")
