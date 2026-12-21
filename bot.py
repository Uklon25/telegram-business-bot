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
import html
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
from aiogram.exceptions import TelegramBadRequest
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

    return Settings(bot_token=bot_token, owner_id=owner_id, port=port, db_path=db_path)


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
        "⏳ исчезающие фото и видео, если ответить на них\n\n"
        "🔍 Проверьте: попросите друга написать вам и удалить сообщение."
    )
    if subscription_line:
        text += "\n\n" + subscription_line
    return text


def format_main_menu(status_line: str) -> str:
    return (
        f"💎 <b>{BRAND_NAME}</b> — бот для защиты ваших чатов.\n\n"
        f"{status_line}\n\n"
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
        "Чтобы сохранить исчезающее фото или видео — ответьте на него любым "
        "сообщением, бот пришлёт файл в личные сообщения.\n\n"
        "⚠️ <b>Отвечайте до того, как откроете фото или видео.</b> "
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


def build_main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="💎 Продлить подписку", callback_data="sub:menu")],
            [InlineKeyboardButton(text="🔥 Бесплатные дни", callback_data="free:menu")],
            [
                InlineKeyboardButton(text="👤 Мой профиль", callback_data="profile:menu"),
                InlineKeyboardButton(text="🆘 Поддержка", callback_data="support:menu"),
            ],
            [InlineKeyboardButton(text="♾ Исчезающие медиа", callback_data="media:info")],
        ]
    )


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
    updated_at INTEGER NOT NULL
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
    referrer_id INTEGER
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
"""


class Database:
    """Small aiosqlite wrapper. All writes are committed immediately."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None
        self._delete_lock = asyncio.Lock()
        self._subscription_lock = asyncio.Lock()

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("База данных не подключена")
        return self._conn

    async def connect(self) -> None:
        if self._conn is not None:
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

        cursor = await self._conn.execute("PRAGMA table_info(payments)")
        payment_columns = {row["name"] for row in await cursor.fetchall()}
        await cursor.close()
        if "refunded_at" not in payment_columns:
            await self._conn.execute(
                "ALTER TABLE payments ADD COLUMN refunded_at INTEGER"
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
    ) -> bool:
        """Remember the first /start of a user; return ``True`` if newly seen."""
        timestamp = int(time.time()) if now is None else now
        cursor = await self.conn.execute(
            """
            INSERT OR IGNORE INTO users (user_id, first_seen_at, referrer_id)
            VALUES (?, ?, ?)
            """,
            (user_id, timestamp, referrer_id),
        )
        inserted = cursor.rowcount > 0
        await cursor.close()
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
    ) -> None:
        self.bot = bot
        self.db = db
        # OWNER_ID from .env is the primary owner and the fallback for updates
        # where the business connection cannot be resolved.
        self.owner_id = owner_id
        # Used for referral links in the "Бесплатные дни" section.
        self.bot_username = (bot_username or "").strip().lstrip("@")
        # connection_id -> (owner user id, owner DM chat id)
        self._owner_cache: dict[str, tuple[int, int]] = {}
        # user_id -> timestamp of the last "subscription required" notice
        self._expired_notified_at: dict[int, int] = {}
        # Admin ID waiting for a user ID after /grant without arguments.
        self._awaiting_grant_for: int | None = None
        # Users who pressed "Использовать промокод" and should send the code next.
        self._awaiting_promo_for: set[int] = set()
        self.router = Router(name="business_logger")
        self.router.message.register(self.handle_successful_payment, F.successful_payment)
        self.router.message.register(self.handle_start, CommandStart())
        self.router.message.register(self.handle_grant_command, Command("grant", "admin"))
        self.router.message.register(
            self.handle_paysupport_command, Command("paysupport", "support")
        )
        self.router.message.register(self.handle_terms_command, Command("terms"))
        self.router.message.register(self.handle_refund_command, Command("refund"))
        self.router.message.register(self.handle_promo_command, Command("promo"))
        self.router.message.register(self.handle_cancel_command, Command("cancel"))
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
            reply_markup=build_main_keyboard(),
        )

    # ----- sending helpers -------------------------------------------------

    async def _send_text(
        self,
        text: str,
        chat_id: int | None = None,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> bool:
        """Send an HTML message to the owner's private chat with the bot."""
        target = self.owner_id if chat_id is None else chat_id
        try:
            await self.bot.send_message(
                chat_id=target,
                text=text,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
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
    ) -> Any:
        """Send one media file (by file_id or upload) to the owner's DM.

        Returns the sent Message. Stickers and video notes cannot have captions
        in Telegram, so for them the caption is sent as a separate text message
        before the file.
        """
        target = self.owner_id if chat_id is None else chat_id

        if msg_type == "photo":
            return await self.bot.send_photo(
                chat_id=target,
                photo=file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                disable_notification=disable_notification,
            )
        if msg_type == "video":
            return await self.bot.send_video(
                chat_id=target,
                video=file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                disable_notification=disable_notification,
            )
        if msg_type == "voice":
            return await self.bot.send_voice(
                chat_id=target,
                voice=file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                disable_notification=disable_notification,
            )
        if msg_type == "animation":
            return await self.bot.send_animation(
                chat_id=target,
                animation=file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                disable_notification=disable_notification,
            )
        if msg_type == "document":
            return await self.bot.send_document(
                chat_id=target,
                document=file_id,
                caption=caption,
                parse_mode=ParseMode.HTML,
                disable_notification=disable_notification,
            )
        if msg_type == "sticker":
            if caption:
                await self._send_text(caption, chat_id=target)
            return await self.bot.send_sticker(
                chat_id=target,
                sticker=file_id,
                disable_notification=disable_notification,
            )
        if msg_type == "video_note":
            if caption:
                await self._send_text(caption, chat_id=target)
            return await self.bot.send_video_note(
                chat_id=target,
                video_note=file_id,
                disable_notification=disable_notification,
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
            await self._send_media_file(msg_type, upload, retry_caption, chat_id=chat_id)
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
    ) -> bool:
        """Send a media file; if that is impossible, still deliver the caption."""
        target = self.owner_id if chat_id is None else chat_id

        if not file_id:
            await self._send_text(caption + f"\n\n⚠️ <i>{missing_note}</i>", chat_id=target)
            return False

        try:
            await self._send_media_file(msg_type, file_id, caption, chat_id=target)
            return True
        except TelegramBadRequest as exc:
            if self._should_retry_via_download(exc):
                logger.info(
                    "Медиа %s нельзя переиспользовать по file_id (%s) — пробую скачать и отправить заново",
                    msg_type,
                    str(exc).split(":")[-1].strip(),
                )
                if await self._send_media_via_download(
                    msg_type, file_id, caption, chat_id=target
                ):
                    return True
            logger.exception(
                "Не удалось отправить медиа типа %s владельцу %s", msg_type, target
            )
            await self._send_text(
                caption + f"\n\n⚠️ <i>{failure_note}</i>", chat_id=target
            )
            return False
        except Exception:
            logger.exception(
                "Не удалось отправить медиа типа %s владельцу %s", msg_type, target
            )
            await self._send_text(
                caption + f"\n\n⚠️ <i>{failure_note}</i>", chat_id=target
            )
            return False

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
        is_new = await self.db.register_user(user_id, referrer_id=referrer_id)
        if is_new and referrer_id is not None:
            await self._apply_referral_bonus(referrer_id, message.from_user)
        await self._send_text(
            format_main_menu(await self._main_menu_status(user_id)),
            chat_id=user_id,
            reply_markup=build_main_keyboard(),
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
            reply_markup=build_main_keyboard(),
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
        self._awaiting_promo_for.discard(self.owner_id)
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

    async def handle_admin_grant_user_id(self, message: Message) -> None:
        """Handle plain text input: admin's target ID or a promo code."""
        if message.from_user is None:
            return
        user_id = message.from_user.id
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
                reply_markup=build_main_keyboard(),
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
            reply_markup=build_main_keyboard(),
        )

    async def handle_cancel_command(self, message: Message) -> None:
        if message.from_user is None:
            return
        user_id = message.from_user.id
        cancelled_grant = False
        if user_id == self.owner_id and self._awaiting_grant_for == self.owner_id:
            self._awaiting_grant_for = None
            cancelled_grant = True
        cancelled_promo = user_id in self._awaiting_promo_for
        self._awaiting_promo_for.discard(user_id)
        if cancelled_grant:
            await self._send_text("❌ Выдача подписки отменена.", chat_id=user_id)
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
                build_main_keyboard(),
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

        if data == "menu:main":
            self._awaiting_promo_for.discard(user_id)
            if user_id == self.owner_id:
                self._awaiting_grant_for = None
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_main_menu(await self._main_menu_status(user_id)),
                build_main_keyboard(),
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
            await callback.answer()
            await self._edit_or_send(
                callback,
                format_profile_promo_prompt(),
                build_back_keyboard("profile:menu"),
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
        """Admin-only buttons for granting a subscription by user ID."""
        data = callback.data or ""
        if callback.from_user.id != self.owner_id:
            await callback.answer("Недоступно.", show_alert=True)
            return

        if data == "adm:cancel":
            self._awaiting_grant_for = None
            self._awaiting_promo_for.discard(self.owner_id)
            await callback.answer()
            await self._edit_or_send(
                callback,
                "❌ Выдача подписки отменена.",
                build_main_keyboard(),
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
            reply_markup=build_main_keyboard(),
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
        await self._edit_or_send(callback, admin_text, build_main_keyboard())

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
            reply_markup=build_main_keyboard(),
        )
        if user_id != self.owner_id:
            username = (
                f"@{message.from_user.username}"
                if message.from_user.username
                else f"id {user_id}"
            )
            await self._send_text(
                "💰 <b>Новый платёж</b>\n\n"
                f"👤 {html.escape(username)}\n"
                f"📦 {html.escape(plan.title)} — {plan.stars} ⭐\n"
                f"{status_line}",
                chat_id=self.owner_id,
            )

    async def handle_business_connection(self, connection: BusinessConnection) -> None:
        previous = await self.db.get_connection(connection.id)
        await self.db.save_connection(connection)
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
                reply_markup=build_main_keyboard(),
            )

    async def handle_business_message(self, message: Message) -> None:
        owner_user, owner_chat = await self._resolve_owner(message.business_connection_id)
        record = parse_message(message, owner_user)
        await self.db.upsert_message(record)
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
        if await self.db.get_message(replied_record.chat_id, replied_record.message_id) is None:
            await self.db.upsert_message(replied_record)

        if not await self._has_access(owner_user):
            await self._notify_subscription_required(owner_user, owner_chat)
            return

        msg_type, file_id, text = extract_content(replied)
        _, sender_name, _ = extract_sender(replied, owner_user)

        # If Telegram did not include the media in reply_to_message (e.g. it has
        # already disappeared), fall back to the copy stored in SQLite.
        if msg_type not in REPLY_FORWARD_TYPES or not file_id:
            row = await self.db.get_message(parsed.chat_id, replied.message_id)
            if row is None:
                return
            if row.get("msg_type") not in REPLY_FORWARD_TYPES or not row.get("file_id"):
                return
            msg_type = str(row["msg_type"])
            file_id = str(row["file_id"])
            text = str(row.get("text") or "")
            sender_name = str(row.get("sender_name") or sender_name)

        # Owner replied to media. Only disappearing (view-once) media should be
        # forwarded. Bot API has no "view once" flag, but regular media can be
        # re-sent by file_id, while self-destructing/expired media is rejected
        # by Telegram ("SelfDestructingPhoto", "FILE_REFERENCE_EXPIRED", ...).
        # Probe silently: a reusable file is deleted right away and not reported.
        caption = format_reply_media_caption(msg_type, sender_name, text)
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
        return True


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


async def self_ping_loop(url: str, interval: float = SELF_PING_INTERVAL) -> None:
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

    db = Database(settings.db_path)
    runner: web.AppRunner | None = None
    self_ping_task: asyncio.Task[None] | None = None

    try:
        await db.connect()
        runner = await start_health_server(settings.port)

        self_ping_url = resolve_self_ping_url()
        if self_ping_url:
            self_ping_task = asyncio.create_task(self_ping_loop(self_ping_url))
            logger.info(
                "Автопинг Render: %s каждые %s с",
                self_ping_url,
                SELF_PING_INTERVAL,
            )

        me = await bot.get_me()
        service = BusinessLogger(
            bot=bot,
            db=db,
            owner_id=settings.owner_id,
            bot_username=me.username or "",
        )
        dispatcher = Dispatcher()
        dispatcher.include_router(service.router)

        logger.info(
            "Бот @%s (id=%s) запущен; OWNER_ID=%s; БД=%s",
            me.username or "?",
            me.id,
            settings.owner_id,
            settings.db_path,
        )
        await dispatcher.start_polling(bot, allowed_updates=ALLOWED_UPDATES)
    finally:
        if self_ping_task is not None:
            self_ping_task.cancel()
            with suppress(asyncio.CancelledError):
                await self_ping_task
        if runner is not None:
            await runner.cleanup()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Остановка бота")
