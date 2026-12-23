import asyncio
import os
import sys
import time
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import aiohttp
from aiogram.types import Message, BusinessConnection, BusinessMessagesDeleted, Chat, ErrorEvent

import bot as app

OWNER_ID = 111
INTERLOCUTOR_ID = 222
CHAT_ID = INTERLOCUTOR_ID
CONN_ID = "conn-1"


def make_message(message_id=1, *, sender_id=INTERLOCUTOR_ID, first_name="Иван", text=None, caption=None,
                 photo=None, video=None, voice=None, video_note=None, sticker=None, document=None,
                 animation=None, reply_to=None, business_connection_id=CONN_ID, sender_business_bot=None,
                 chat_id=CHAT_ID, date=1700000000, successful_payment=None,
                 username=None, chat_username=None):
    chat = {"id": chat_id, "type": "private", "first_name": "Иван" if chat_id == INTERLOCUTOR_ID else "Владелец"}
    if chat_username:
        chat["username"] = chat_username
    from_user = {"id": sender_id, "is_bot": False, "first_name": first_name, "last_name": "Петров" if first_name == "Иван" else ""}
    if username:
        from_user["username"] = username
    data = {
        "message_id": message_id,
        "date": date,
        "chat": chat,
        "from": from_user,
    }
    if business_connection_id is not None:
        data["business_connection_id"] = business_connection_id
    if sender_business_bot is not None:
        data["sender_business_bot"] = sender_business_bot
    if successful_payment is not None:
        data["successful_payment"] = successful_payment
    for key, value in [("text", text), ("caption", caption), ("photo", photo), ("video", video),
                       ("voice", voice), ("video_note", video_note), ("sticker", sticker),
                       ("document", document), ("animation", animation)]:
        if value is not None:
            data[key] = value
    if reply_to is not None:
        data["reply_to_message"] = reply_to.model_dump(by_alias=True, exclude_none=True, mode="json")
    return Message.model_validate(data)


def media_message(message_id, msg_type, *, sender_id=INTERLOCUTOR_ID, first_name="Иван", caption=None, reply_to=None):
    common = {"message_id": message_id, "sender_id": sender_id, "first_name": first_name, "caption": caption, "reply_to": reply_to}
    if msg_type == "photo":
        return make_message(**common, photo=[
            {"file_id": "photo_small", "file_unique_id": "ps", "width": 90, "height": 90},
            {"file_id": "photo_big", "file_unique_id": "pb", "width": 1280, "height": 720, "file_size": 12345},
        ])
    if msg_type == "video":
        return make_message(**common, video={"file_id": "video_1", "file_unique_id": "v1", "width": 1280, "height": 720, "duration": 5})
    if msg_type == "voice":
        return make_message(**common, voice={"file_id": "voice_1", "file_unique_id": "vo1", "duration": 7})
    if msg_type == "video_note":
        return make_message(**common, video_note={"file_id": "note_1", "file_unique_id": "vn1", "duration": 5, "length": 240})
    if msg_type == "sticker":
        return make_message(**common, sticker={"file_id": "sticker_1", "file_unique_id": "st1", "type": "regular", "width": 512, "height": 512, "is_animated": False, "is_video": False})
    if msg_type == "document":
        return make_message(**common, document={"file_id": "doc_1", "file_unique_id": "d1", "file_name": "a.pdf"})
    if msg_type == "animation":
        return make_message(**common, animation={"file_id": "gif_1", "file_unique_id": "g1", "width": 320, "height": 240, "duration": 2},
                            document={"file_id": "gif_doc_1", "file_unique_id": "gd1", "file_name": "a.mp4"})
    raise ValueError(msg_type)


def deleted_update(chat_id, message_ids):
    return BusinessMessagesDeleted.model_validate({
        "business_connection_id": CONN_ID,
        "chat": {"id": chat_id, "type": "private", "first_name": "Иван"},
        "message_ids": message_ids,
    })


class FakeBot:
    def __init__(self):
        from types import SimpleNamespace
        self.send_message = AsyncMock()
        self.send_photo = AsyncMock()
        self.send_video = AsyncMock()
        self.send_voice = AsyncMock()
        self.send_video_note = AsyncMock()
        self.send_sticker = AsyncMock()
        self.send_document = AsyncMock()
        self.send_animation = AsyncMock()
        self.get_file = AsyncMock()
        self.download_file = AsyncMock()
        self.get_business_connection = AsyncMock()
        self.delete_message = AsyncMock()
        self.send_invoice = AsyncMock()
        self.answer_pre_checkout_query = AsyncMock()
        self.edit_message_text = AsyncMock()
        self.refund_star_payment = AsyncMock(return_value=True)
        self.get_my_star_balance = AsyncMock(return_value=SimpleNamespace(amount=321))
        self.get_star_transactions = AsyncMock(return_value=SimpleNamespace(transactions=[]))


class BotTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from types import SimpleNamespace
        self.db = app.Database(":memory:")
        await self.db.connect()
        self.bot = FakeBot()
        self.bot.get_business_connection.return_value = SimpleNamespace(
            id=CONN_ID,
            user=SimpleNamespace(id=OWNER_ID),
            user_chat_id=OWNER_ID,
            is_enabled=True,
        )
        self.service = app.BusinessLogger(self.bot, self.db, OWNER_ID, bot_username="test_bot")

    async def asyncTearDown(self):
        await self.db.close()

    def sent_texts(self):
        return [call.kwargs["text"] for call in self.bot.send_message.await_args_list]

    async def test_01_handlers_registered_and_updates_resolved(self):
        self.assertEqual(len(self.service.router.business_message.handlers), 1)
        self.assertEqual(len(self.service.router.edited_business_message.handlers), 1)
        self.assertEqual(len(self.service.router.deleted_business_messages.handlers), 1)
        self.assertEqual(len(self.service.router.business_connection.handlers), 1)
        self.assertEqual(len(self.service.router.pre_checkout_query.handlers), 1)
        self.assertEqual(len(self.service.router.callback_query.handlers), 4)
        from aiogram import Dispatcher
        dp = Dispatcher()
        dp.include_router(self.service.router)
        used = set(dp.resolve_used_update_types())
        self.assertTrue({"message", "callback_query", "pre_checkout_query",
                         "business_message", "edited_business_message",
                         "deleted_business_messages", "business_connection"}.issubset(used))
        self.assertNotIn("error", used)
        self.assertEqual(
            set(app.ALLOWED_UPDATES),
            {"message", "callback_query", "pre_checkout_query", "business_connection",
             "business_message", "edited_business_message", "deleted_business_messages"},
        )

    async def test_02_saves_incoming_text_and_outgoing(self):
        incoming = make_message(10, text="Привет, <мир> & все")
        await self.service.handle_business_message(incoming)
        row = await self.db.get_message(CHAT_ID, 10)
        self.assertEqual(row["chat_id"], CHAT_ID)
        self.assertEqual(row["message_id"], 10)
        self.assertEqual(row["sender_id"], INTERLOCUTOR_ID)
        self.assertEqual(row["sender_name"], "Иван Петров")
        self.assertEqual(row["msg_type"], "text")
        self.assertEqual(row["text"], "Привет, <мир> & все")
        self.assertIsNone(row["file_id"])
        self.assertEqual(row["is_owner"], 0)
        self.assertEqual(row["business_connection_id"], CONN_ID)

        outgoing = make_message(11, sender_id=OWNER_ID, first_name="Владелец", text="Ответ владельца")
        await self.service.handle_business_message(outgoing)
        row = await self.db.get_message(CHAT_ID, 11)
        self.assertEqual(row["sender_id"], OWNER_ID)
        self.assertEqual(row["is_owner"], 1)
        self.assertEqual(row["sender_name"], "Владелец")
        self.bot.send_message.assert_not_awaited()

    async def test_03_saves_all_media_types(self):
        expected = {
            "photo": "photo_big",
            "video": "video_1",
            "voice": "voice_1",
            "video_note": "note_1",
            "sticker": "sticker_1",
            "document": "doc_1",
            "animation": "gif_1",
        }
        for idx, (msg_type, file_id) in enumerate(expected.items(), start=100):
            msg = media_message(idx, msg_type, caption=f"caption {msg_type}" if msg_type != "sticker" else None)
            await self.service.handle_business_message(msg)
            row = await self.db.get_message(CHAT_ID, idx)
            self.assertEqual(row["msg_type"], msg_type, msg_type)
            self.assertEqual(row["file_id"], file_id, msg_type)
            if msg_type != "sticker":
                self.assertEqual(row["text"], f"caption {msg_type}", msg_type)
            else:
                self.assertEqual(row["text"], "", msg_type)

    async def test_04_edit_by_interlocutor_notifies_html_and_updates_db(self):
        await self.service.handle_business_message(make_message(20, text="Старый <текст> & Co"))
        edited = make_message(20, text="Новый <текст> & Co")
        await self.service.handle_edited_business_message(edited)
        row = await self.db.get_message(CHAT_ID, 20)
        self.assertEqual(row["text"], "Новый <текст> & Co")
        self.assertEqual(row["msg_type"], "text")
        self.assertEqual(self.bot.send_message.await_count, 1)
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], OWNER_ID)
        self.assertEqual(kwargs["parse_mode"], "HTML")
        text = kwargs["text"]
        self.assertIn("<blockquote>", text)
        self.assertIn("Было: Старый &lt;текст&gt; &amp; Co", text)
        self.assertIn("Стало: Новый &lt;текст&gt; &amp; Co", text)
        self.assertIn("Иван Петров", text)
        self.assertLessEqual(len(text), 4096)

    async def test_05_edit_by_owner_updates_db_without_notification(self):
        await self.service.handle_business_message(make_message(21, text="Моё сообщение"))
        await self.service.handle_edited_business_message(make_message(21, sender_id=OWNER_ID, first_name="Владелец", text="Моё исправленное"))
        row = await self.db.get_message(CHAT_ID, 21)
        self.assertEqual(row["text"], "Моё исправленное")
        self.bot.send_message.assert_not_awaited()

    async def test_06_edit_of_unknown_message_still_notifies(self):
        await self.service.handle_edited_business_message(make_message(22, text="Отредактировано без исходника"))
        row = await self.db.get_message(CHAT_ID, 22)
        self.assertEqual(row["text"], "Отредактировано без исходника")
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertIn("Было:", self.bot.send_message.await_args.kwargs["text"])
        self.assertIn("Стало: Отредактировано без исходника", self.bot.send_message.await_args.kwargs["text"])

    async def test_07_edit_caption_media(self):
        await self.service.handle_business_message(media_message(23, "photo", caption="Старая подпись"))
        await self.service.handle_edited_business_message(media_message(23, "photo", caption="Новая подпись"))
        row = await self.db.get_message(CHAT_ID, 23)
        self.assertEqual(row["text"], "Новая подпись")
        self.assertEqual(row["msg_type"], "photo")
        self.assertEqual(row["file_id"], "photo_big")
        text = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("Было: [Фото] Старая подпись", text)
        self.assertIn("Стало: [Фото] Новая подпись", text)

    async def test_08_edit_same_content_no_notification(self):
        await self.service.handle_business_message(make_message(24, text="Одинаково"))
        await self.service.handle_edited_business_message(make_message(24, text="Одинаково"))
        self.bot.send_message.assert_not_awaited()

    async def test_09_delete_multiple_texts_grouped_numbered(self):
        for mid, txt in [(30, "Первое"), (31, "Второе"), (32, "Третье")]:
            await self.service.handle_business_message(make_message(mid, text=txt))
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [32, 30, 31]))
        self.assertEqual(self.bot.send_message.await_count, 1)
        text = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("1. Первое", text)
        self.assertIn("2. Второе", text)
        self.assertIn("3. Третье", text)
        self.assertIn("Удалены сообщения: 3", text)
        self.assertLess(text.index("1. Первое"), text.index("2. Второе"))
        self.assertLess(text.index("2. Второе"), text.index("3. Третье"))
        self.assertLessEqual(len(text), 4096)
        for mid in (30, 31, 32):
            row = await self.db.get_message(CHAT_ID, mid)
            self.assertEqual(row["is_deleted"], 1)
            self.assertIsNotNone(row["deleted_at"])
            self.assertEqual(row["text"], {30: "Первое", 31: "Второе", 32: "Третье"}[mid])

    async def test_10_delete_single_text(self):
        await self.service.handle_business_message(make_message(33, text="Одинокое <сообщение>"))
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [33]))
        self.assertEqual(self.bot.send_message.await_count, 1)
        text = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("<blockquote>Одинокое &lt;сообщение&gt;</blockquote>", text)
        self.assertNotIn("1. ", text)

    async def test_11_delete_own_text_ignored(self):
        await self.service.handle_business_message(make_message(34, sender_id=OWNER_ID, first_name="Владелец", text="Моё"))
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [34]))
        self.bot.send_message.assert_not_awaited()
        row = await self.db.get_message(CHAT_ID, 34)
        self.assertEqual(row["is_deleted"], 1)

    async def test_12_delete_media_types(self):
        cases = [
            ("photo", "send_photo", "photo"),
            ("video", "send_video", "video"),
            ("voice", "send_voice", "voice"),
            ("sticker", "send_sticker", "sticker"),
            ("video_note", "send_video_note", "video_note"),
            ("document", "send_document", "document"),
            ("animation", "send_animation", "animation"),
        ]
        ids = {}
        for i, (msg_type, _, _) in enumerate(cases, start=40):
            await self.service.handle_business_message(media_message(i, msg_type, caption="Подпись <b>"))
            ids[msg_type] = i

        for msg_type, method_name, param in cases:
            self.bot.send_message.reset_mock()
            for _, m, _ in cases:
                getattr(self.bot, m).reset_mock()
            mid = ids[msg_type]
            await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [mid]))
            method = getattr(self.bot, method_name)
            self.assertEqual(method.await_count, 1, msg_type)
            kwargs = method.await_args.kwargs
            self.assertEqual(kwargs["chat_id"], OWNER_ID, msg_type)
            self.assertEqual(kwargs[param], f"{'photo_big' if msg_type == 'photo' else {'video': 'video_1', 'voice': 'voice_1', 'sticker': 'sticker_1', 'video_note': 'note_1', 'document': 'doc_1', 'animation': 'gif_1'}[msg_type]}", msg_type)
            if msg_type in {"sticker", "video_note"}:
                # caption cannot be attached to these types -> separate message first
                self.assertEqual(self.bot.send_message.await_count, 1, msg_type)
                cap = self.bot.send_message.await_args.kwargs["text"]
                self.assertIn("Удалено:", cap)
                self.assertIn("Подпись &lt;b&gt;", cap)
            else:
                self.assertEqual(self.bot.send_message.await_count, 0, msg_type)
                cap = kwargs["caption"]
                self.assertEqual(kwargs["parse_mode"], "HTML")
                self.assertIn("Удалено:", cap)
                self.assertIn("Подпись &lt;b&gt;", cap)
                self.assertLessEqual(len(cap), 1024, msg_type)

    async def test_13_delete_media_without_file_id_falls_back_to_caption(self):
        await self.service.handle_business_message(make_message(50, text="", photo=[
            {"file_id": "p1", "file_unique_id": "u1", "width": 10, "height": 10},
        ]))
        # simulate a corrupted row without file_id
        await self.db.conn.execute("UPDATE messages SET file_id = NULL WHERE chat_id = ? AND message_id = ?", (CHAT_ID, 50))
        await self.db.conn.commit()
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [50]))
        self.bot.send_photo.assert_not_awaited()
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertIn("Удалено: Фото", self.bot.send_message.await_args.kwargs["text"])
        self.assertIn("file_id", self.bot.send_message.await_args.kwargs["text"])

    async def test_14_delete_media_send_failure_falls_back(self):
        await self.service.handle_business_message(media_message(51, "voice", caption="Голос"))
        self.bot.send_voice.side_effect = RuntimeError("boom")
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [51]))
        self.bot.send_voice.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertIn("Не удалось отправить файл", self.bot.send_message.await_args.kwargs["text"])

    async def test_15_delete_mixed_text_and_media_and_owner(self):
        await self.service.handle_business_message(make_message(60, text="Текст 1"))
        await self.service.handle_business_message(make_message(61, text="Текст 2"))
        await self.service.handle_business_message(media_message(62, "photo", caption="Фото caption"))
        await self.service.handle_business_message(make_message(63, sender_id=OWNER_ID, first_name="Владелец", text="Моё"))
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [60, 61, 62, 63]))
        self.assertEqual(self.bot.send_message.await_count, 1)
        text = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("1. Текст 1", text)
        self.assertIn("2. Текст 2", text)
        self.assertNotIn("Моё", text)
        self.bot.send_photo.assert_awaited_once()
        kwargs = self.bot.send_photo.await_args.kwargs
        self.assertEqual(kwargs["photo"], "photo_big")
        self.assertIn("Фото caption", kwargs["caption"])

    async def test_16_delete_unknown_and_repeat_ignored(self):
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [999]))
        self.bot.send_message.assert_not_awaited()
        await self.service.handle_business_message(make_message(70, text="Один раз"))
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [70]))
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [70]))
        self.assertEqual(self.bot.send_message.await_count, 1)

    async def test_17_reply_to_regular_photo_is_probed_and_not_forwarded(self):
        from types import SimpleNamespace
        original = media_message(80, "photo", caption="Обычное фото")
        await self.service.handle_business_message(original)
        self.bot.send_photo.return_value = SimpleNamespace(message_id=777)
        reply = make_message(81, sender_id=OWNER_ID, first_name="Владелец", text="Сохрани", reply_to=original)
        await self.service.handle_business_message(reply)
        # Regular (reusable) media: silent probe is sent and immediately deleted.
        self.bot.send_photo.assert_awaited_once()
        kwargs = self.bot.send_photo.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], OWNER_ID)
        self.assertEqual(kwargs["photo"], "photo_big")
        self.assertIsNone(kwargs["caption"])
        self.assertTrue(kwargs["disable_notification"])
        self.bot.delete_message.assert_awaited_once_with(chat_id=OWNER_ID, message_id=777)
        self.bot.send_message.assert_not_awaited()
        # reply message itself saved too
        self.assertEqual((await self.db.get_message(CHAT_ID, 81))["text"], "Сохрани")

    async def test_18_reply_to_self_destructing_voice_uses_db_and_forwards(self):
        import io
        from types import SimpleNamespace
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendVoice
        original = media_message(82, "voice", caption="Голос из БД")
        await self.service.handle_business_message(original)
        self.bot.send_voice.side_effect = [
            TelegramBadRequest(
                method=SendVoice(chat_id=OWNER_ID, voice="voice_1"),
                message="Bad Request: can't use file of type SelfDestructingVoice as Voice",
            ),
            TelegramBadRequest(
                method=SendVoice(chat_id=OWNER_ID, voice="voice_1"),
                message="Bad Request: can't use file of type SelfDestructingVoice as Voice",
            ),
            SimpleNamespace(message_id=888),
        ]
        self.bot.get_file.return_value = SimpleNamespace(file_path="voice/file_1.ogg")
        self.bot.download_file.return_value = io.BytesIO(b"ogg-bytes")
        # reply_to_message has no voice (as if it already disappeared), only message_id
        reply = make_message(83, sender_id=OWNER_ID, first_name="Владелец", text="Ответ", reply_to=make_message(82, text=""))
        await self.service.handle_business_message(reply)
        self.assertEqual(self.bot.send_voice.await_count, 3)
        last = self.bot.send_voice.await_args_list[-1].kwargs
        self.assertEqual(last["chat_id"], OWNER_ID)
        self.assertIsInstance(last["voice"], app.BufferedInputFile)
        self.assertIn("Голос из БД", last["caption"])
        self.assertIn("Иван Петров", last["caption"])
        self.bot.delete_message.assert_not_awaited()

    async def test_19_reply_to_regular_video_note_video_and_sticker_behavior(self):
        from types import SimpleNamespace
        for mid, msg_type, method_name, param in [(84, "video_note", "send_video_note", "video_note"),
                                                  (85, "video", "send_video", "video")]:
            original = media_message(mid, msg_type, caption="Медиа")
            await self.service.handle_business_message(original)
            self.bot.send_message.reset_mock()
            self.bot.delete_message.reset_mock()
            method = getattr(self.bot, method_name)
            method.reset_mock()
            method.return_value = SimpleNamespace(message_id=500 + mid)
            reply = make_message(mid + 10, sender_id=OWNER_ID, first_name="Владелец", text="+", reply_to=original)
            await self.service.handle_business_message(reply)
            self.assertEqual(method.await_count, 1, msg_type)
            self.assertEqual(method.await_args.kwargs["chat_id"], OWNER_ID)
            self.assertEqual(method.await_args.kwargs[param], "note_1" if msg_type == "video_note" else "video_1")
            self.assertTrue(method.await_args.kwargs["disable_notification"])
            self.bot.delete_message.assert_awaited_once_with(
                chat_id=OWNER_ID, message_id=500 + mid
            )
            self.bot.send_message.assert_not_awaited()

        # sticker is stored but not in reply-forward list -> no forwarding
        sticker = media_message(86, "sticker")
        await self.service.handle_business_message(sticker)
        self.bot.send_sticker.reset_mock()
        reply = make_message(96, sender_id=OWNER_ID, first_name="Владелец", text="+", reply_to=sticker)
        await self.service.handle_business_message(reply)
        self.bot.send_sticker.assert_not_awaited()

    async def test_20_interlocutor_reply_does_not_forward(self):
        original = media_message(87, "photo")
        await self.service.handle_business_message(original)
        reply = make_message(88, sender_id=INTERLOCUTOR_ID, text="Ответ собеседника", reply_to=original)
        await self.service.handle_business_message(reply)
        self.bot.send_photo.assert_not_awaited()

    async def test_21_owner_reply_to_text_does_not_forward(self):
        original = make_message(89, text="Просто текст")
        await self.service.handle_business_message(original)
        reply = make_message(90, sender_id=OWNER_ID, first_name="Владелец", text="Ответ", reply_to=original)
        await self.service.handle_business_message(reply)
        self.bot.send_photo.assert_not_awaited()
        self.bot.send_video.assert_not_awaited()
        self.bot.send_voice.assert_not_awaited()
        self.bot.send_video_note.assert_not_awaited()

    async def test_22_business_connection_saved(self):
        conn = BusinessConnection.model_validate({
            "id": CONN_ID,
            "user": {"id": OWNER_ID, "is_bot": False, "first_name": "Владелец"},
            "user_chat_id": OWNER_ID,
            "date": 1700000000,
            "is_enabled": True,
        })
        await self.service.handle_business_connection(conn)
        cur = await self.db.conn.execute("SELECT * FROM business_connections WHERE connection_id = ?", (CONN_ID,))
        row = await cur.fetchone()
        await cur.close()
        self.assertEqual(row["user_id"], OWNER_ID)
        self.assertEqual(row["is_enabled"], 1)

    async def test_23_long_texts_are_chunked_under_limit(self):
        for i in range(20):
            await self.service.handle_business_message(make_message(200 + i, text=(f"Сообщение {i} " + "x" * 1200)))
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, list(range(200, 220))))
        self.assertGreater(self.bot.send_message.await_count, 1)
        all_text = "\n".join(self.sent_texts())
        for i in range(20):
            self.assertIn(f"{i + 1}. Сообщение {i}", all_text)
        for call in self.bot.send_message.await_args_list:
            self.assertLessEqual(len(call.kwargs["text"]), 4096)

    async def test_24_escape_clip(self):
        self.assertEqual(app.escape_clip("a<b>&c", 100), "a&lt;b&gt;&amp;c")
        clipped = app.escape_clip("&" * 100, 20)
        self.assertLessEqual(len(clipped), 20)
        self.assertTrue(clipped.endswith("…"))
        self.assertEqual(app.escape_clip("", 10), "")

    async def test_25_sender_business_bot_is_owner(self):
        msg = make_message(300, sender_id=555, first_name="Другой бот", text="Автоответ", sender_business_bot={"id": 555, "is_bot": True, "first_name": "Другой бот"})
        await self.service.handle_business_message(msg)
        row = await self.db.get_message(CHAT_ID, 300)
        self.assertEqual(row["is_owner"], 1)
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [300]))
        self.bot.send_message.assert_not_awaited()

    async def test_26_error_handler(self):
        from aiogram.types import Update
        try:
            raise RuntimeError("boom")
        except RuntimeError as exc:
            event = ErrorEvent(update=Update(update_id=1, message=make_message(1)), exception=exc)
        self.assertTrue(await self.service.handle_error(event))

    async def test_27_self_destructing_photo_downloaded_and_resent(self):
        import io
        from types import SimpleNamespace
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendPhoto
        from aiogram.types import BufferedInputFile

        self.bot.send_photo.side_effect = [
            TelegramBadRequest(
                method=SendPhoto(chat_id=OWNER_ID, photo="self_photo_id"),
                message="Bad Request: can't use file of type SelfDestructingPhoto as Photo",
            ),
            None,
        ]
        self.bot.get_file.return_value = SimpleNamespace(file_path="photos/file_1.jpg")
        self.bot.download_file.return_value = io.BytesIO(b"fake-jpeg-bytes")

        ok = await self.service.send_media_with_fallback(
            "photo", "self_photo_id", "caption", failure_note="fail"
        )
        self.assertTrue(ok)
        self.assertEqual(self.bot.send_photo.await_count, 2)
        second = self.bot.send_photo.await_args_list[1].kwargs
        self.assertEqual(second["chat_id"], OWNER_ID)
        self.assertIsInstance(second["photo"], BufferedInputFile)
        self.assertEqual(second["photo"].data, b"fake-jpeg-bytes")
        self.assertEqual(second["caption"], "caption")
        self.bot.send_message.assert_not_awaited()
        self.bot.get_file.assert_awaited_once_with("self_photo_id")
        self.bot.download_file.assert_awaited_once_with("photos/file_1.jpg")

    async def test_28_self_destructing_download_failure_falls_back_to_caption(self):
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendPhoto

        self.bot.send_photo.side_effect = TelegramBadRequest(
            method=SendPhoto(chat_id=OWNER_ID, photo="self_photo_id"),
            message="Bad Request: can't use file of type SelfDestructingPhoto as Photo",
        )
        self.bot.get_file.side_effect = RuntimeError("download not allowed")
        ok = await self.service.send_media_with_fallback(
            "photo", "self_photo_id", "caption", failure_note="fail"
        )
        self.assertFalse(ok)
        self.assertEqual(self.bot.send_photo.await_count, 1)
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertIn("fail", self.bot.send_message.await_args.kwargs["text"])

    async def test_29_reply_saves_self_destructing_original_in_db(self):
        import io
        from types import SimpleNamespace
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendPhoto

        # Telegram may not deliver view-once media as business_message, only in reply_to_message.
        original = media_message(97, "photo", caption="")
        self.bot.send_photo.side_effect = [
            TelegramBadRequest(
                method=SendPhoto(chat_id=OWNER_ID, photo="photo_big"),
                message="Bad Request: can't use file of type SelfDestructingPhoto as Photo",
            ),
            TelegramBadRequest(
                method=SendPhoto(chat_id=OWNER_ID, photo="photo_big"),
                message="Bad Request: can't use file of type SelfDestructingPhoto as Photo",
            ),
            SimpleNamespace(message_id=901),
        ]
        self.bot.get_file.return_value = SimpleNamespace(file_path="photos/self_97.jpg")
        self.bot.download_file.return_value = io.BytesIO(b"self-photo-bytes")
        reply = make_message(98, sender_id=OWNER_ID, first_name="Владелец", text=".", reply_to=original)
        await self.service.handle_business_message(reply)
        row = await self.db.get_message(CHAT_ID, 97)
        self.assertIsNotNone(row)
        self.assertEqual(row["msg_type"], "photo")
        self.assertEqual(row["file_id"], "photo_big")
        self.assertEqual(row["is_owner"], 0)
        self.assertEqual(self.bot.send_photo.await_count, 3)
        self.assertEqual(self.bot.send_photo.await_args_list[0].kwargs["photo"], "photo_big")
        last = self.bot.send_photo.await_args_list[-1].kwargs
        self.assertIsInstance(last["photo"], app.BufferedInputFile)
        self.assertEqual(last["photo"].data, b"self-photo-bytes")
        self.assertEqual(last["chat_id"], OWNER_ID)
        self.bot.delete_message.assert_not_awaited()

    async def test_30_file_reference_expired_video_note_downloaded_and_resent(self):
        import io
        from types import SimpleNamespace
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendVideoNote
        from aiogram.types import BufferedInputFile

        self.bot.send_video_note.side_effect = [
            TelegramBadRequest(
                method=SendVideoNote(chat_id=OWNER_ID, video_note="note_self_id"),
                message="Bad Request: FILE_REFERENCE_EXPIRED",
            ),
            None,
        ]
        self.bot.get_file.return_value = SimpleNamespace(file_path="video_notes/file_5.mp4")
        self.bot.download_file.return_value = io.BytesIO(b"fake-mp4-bytes")

        ok = await self.service.send_media_with_fallback(
            "video_note", "note_self_id", "caption", failure_note="fail"
        )
        self.assertTrue(ok)
        # caption is sent separately because video notes cannot carry captions
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertEqual(self.bot.send_message.await_args.kwargs["text"], "caption")
        self.assertEqual(self.bot.send_video_note.await_count, 2)
        second = self.bot.send_video_note.await_args_list[1].kwargs
        self.assertEqual(second["chat_id"], OWNER_ID)
        self.assertIsInstance(second["video_note"], BufferedInputFile)
        self.assertEqual(second["video_note"].data, b"fake-mp4-bytes")
        self.assertEqual(second["video_note"].filename, "file_5.mp4")
        self.bot.get_file.assert_awaited_once_with("note_self_id")
        self.bot.download_file.assert_awaited_once_with("video_notes/file_5.mp4")

    async def test_31_friend_connection_notifications_go_to_friend(self):
        import io
        from types import SimpleNamespace
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import SendPhoto

        friend_id = 333
        friend_conn = "friend-conn"
        await self.service.handle_business_connection(SimpleNamespace(
            id=friend_conn,
            user=SimpleNamespace(id=friend_id),
            user_chat_id=friend_id,
            is_enabled=True,
        ))
        # New enabled connection greets the friend with the welcome message.
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"], friend_id)
        self.assertIn("Бот подключён", self.bot.send_message.await_args.kwargs["text"])
        self.assertIn("Подписка не активна", self.bot.send_message.await_args.kwargs["text"])
        self.assertIsNotNone(self.bot.send_message.await_args.kwargs["reply_markup"])
        self.bot.send_message.reset_mock()

        # Friend paid for a month.
        await self.db.add_subscription_payment(
            user_id=friend_id, plan_id="1m", stars=69, days=30, charge_id="friend-31",
        )

        # 1) Friend replies to a disappearing photo: file must go to friend's DM.
        self.bot.send_photo.side_effect = [
            TelegramBadRequest(
                method=SendPhoto(chat_id=friend_id, photo="photo_big"),
                message="Bad Request: can't use file of type SelfDestructingPhoto as Photo",
            ),
            TelegramBadRequest(
                method=SendPhoto(chat_id=friend_id, photo="photo_big"),
                message="Bad Request: can't use file of type SelfDestructingPhoto as Photo",
            ),
            SimpleNamespace(message_id=902),
        ]
        self.bot.get_file.return_value = SimpleNamespace(file_path="photos/friend_120.jpg")
        self.bot.download_file.return_value = io.BytesIO(b"friend-photo")
        original = media_message(120, "photo")
        reply = make_message(
            121, sender_id=friend_id, first_name="Друг", text=".",
            reply_to=original, business_connection_id=friend_conn, chat_id=INTERLOCUTOR_ID,
        )
        await self.service.handle_business_message(reply)
        self.assertEqual(self.bot.send_photo.await_count, 3)
        self.assertEqual(self.bot.send_photo.await_args_list[-1].kwargs["chat_id"], friend_id)
        self.assertIsInstance(
            self.bot.send_photo.await_args_list[-1].kwargs["photo"], app.BufferedInputFile
        )

        # Friend's own message is stored as owner=1 for friend's connection.
        row = await self.db.get_message(INTERLOCUTOR_ID, 121)
        self.assertEqual(row["is_owner"], 1)

        # 2) Interlocutor edits a message in friend's chat: notification to friend.
        incoming = make_message(122, text="до правки", business_connection_id=friend_conn)
        await self.service.handle_business_message(incoming)
        edited = make_message(122, text="после правки", business_connection_id=friend_conn)
        await self.service.handle_edited_business_message(edited)
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"], friend_id)
        self.assertIn("после правки", self.bot.send_message.await_args.kwargs["text"])

        # 3) Interlocutor deletes a message in friend's chat: notification to friend.
        deleted = BusinessMessagesDeleted.model_validate({
            "business_connection_id": friend_conn,
            "chat": {"id": CHAT_ID, "type": "private", "first_name": "Иван"},
            "message_ids": [122],
        })
        await self.service.handle_deleted_business_messages(deleted)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"], friend_id)

    async def test_32_unknown_connection_is_fetched_and_cached(self):
        from types import SimpleNamespace
        conn_id = "late-conn"
        friend_id = 444
        self.bot.get_business_connection.return_value = SimpleNamespace(
            id=conn_id,
            user=SimpleNamespace(id=friend_id),
            user_chat_id=friend_id,
            is_enabled=True,
        )
        # Message arrives before business_connection update.
        await self.service.handle_business_message(
            make_message(130, sender_id=friend_id, first_name="Друг", text="привет",
                         business_connection_id=conn_id, chat_id=INTERLOCUTOR_ID)
        )
        self.bot.get_business_connection.assert_awaited_once_with(conn_id)
        row = await self.db.get_connection(conn_id)
        self.assertIsNotNone(row)
        self.assertEqual(row["user_id"], friend_id)
        # Cached: second message must not call get_business_connection again.
        await self.service.handle_business_message(
            make_message(131, text="ответ", business_connection_id=conn_id)
        )
        self.assertEqual(self.bot.get_business_connection.await_count, 1)

    async def test_33_stale_is_owner_rows_on_friend_connection(self):
        from types import SimpleNamespace
        friend_id = 555
        friend_conn = "friend-conn-stale"
        await self.service.handle_business_connection(SimpleNamespace(
            id=friend_conn,
            user=SimpleNamespace(id=friend_id),
            user_chat_id=friend_id,
            is_enabled=True,
        ))
        self.bot.send_message.reset_mock()  # drop the welcome message
        await self.db.add_subscription_payment(
            user_id=friend_id, plan_id="1m", stars=69, days=30, charge_id="friend-33",
        )

        # Rows stored before the friend connection was recognized: is_owner was
        # computed against the primary OWNER_ID (111).
        # - 140: sent by primary owner => for the friend it is an incoming message,
        #   but stored is_owner=1 (stale) -> must still notify the friend.
        # - 141: sent by the friend => stored is_owner=0 (stale) -> must NOT notify.
        await self.db.upsert_message(app.ParsedMessage(
            chat_id=CHAT_ID, message_id=140, sender_id=OWNER_ID,
            sender_name="Основной владелец", msg_type="text", text="входящее для друга",
            file_id=None, business_connection_id=friend_conn, is_owner=True,
            reply_to_message_id=None, timestamp=1700000000,
        ))
        await self.db.upsert_message(app.ParsedMessage(
            chat_id=CHAT_ID, message_id=141, sender_id=friend_id,
            sender_name="Друг", msg_type="text", text="исходящее друга",
            file_id=None, business_connection_id=friend_conn, is_owner=False,
            reply_to_message_id=None, timestamp=1700000001,
        ))

        deleted = BusinessMessagesDeleted.model_validate({
            "business_connection_id": friend_conn,
            "chat": {"id": CHAT_ID, "type": "private", "first_name": "Иван"},
            "message_ids": [140, 141],
        })
        await self.service.handle_deleted_business_messages(deleted)

        self.assertEqual(self.bot.send_message.await_count, 1)
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], friend_id)
        self.assertIn("входящее для друга", kwargs["text"])
        self.assertNotIn("исходящее друга", kwargs["text"])

    async def test_34_stale_is_owner_zero_for_primary_owner_is_ignored(self):
        await self.db.upsert_message(app.ParsedMessage(
            chat_id=CHAT_ID, message_id=150, sender_id=OWNER_ID,
            sender_name="Владелец", msg_type="text", text="своё сообщение",
            file_id=None, business_connection_id=CONN_ID, is_owner=False,
            reply_to_message_id=None, timestamp=1700000000,
        ))
        deleted = BusinessMessagesDeleted.model_validate({
            "business_connection_id": CONN_ID,
            "chat": {"id": CHAT_ID, "type": "private", "first_name": "Иван"},
            "message_ids": [150],
        })
        await self.service.handle_deleted_business_messages(deleted)
        self.bot.send_message.assert_not_awaited()

    async def test_35_old_connection_rows_found_on_delete_after_reconnect(self):
        from types import SimpleNamespace
        old_conn = "old-conn-owner"
        new_conn = "new-conn-owner"
        for conn_id, enabled in [(old_conn, True), (old_conn, False), (new_conn, True)]:
            await self.service.handle_business_connection(SimpleNamespace(
                id=conn_id,
                user=SimpleNamespace(id=OWNER_ID),
                user_chat_id=OWNER_ID,
                is_enabled=enabled,
            ))
        self.bot.send_message.reset_mock()

        # Message saved before reconnect belongs to the old connection_id.
        await self.db.upsert_message(app.ParsedMessage(
            chat_id=CHAT_ID, message_id=160, sender_id=INTERLOCUTOR_ID,
            sender_name="Иван", msg_type="text", text="старое сообщение",
            file_id=None, business_connection_id=old_conn, is_owner=False,
            reply_to_message_id=None, timestamp=1700000000,
        ))
        deleted = BusinessMessagesDeleted.model_validate({
            "business_connection_id": new_conn,
            "chat": {"id": CHAT_ID, "type": "private", "first_name": "Иван"},
            "message_ids": [160],
        })
        await self.service.handle_deleted_business_messages(deleted)
        self.assertEqual(self.bot.send_message.await_count, 1)
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], OWNER_ID)
        self.assertIn("старое сообщение", kwargs["text"])
        row = await self.db.get_message(CHAT_ID, 160)
        self.assertEqual(row["is_deleted"], 1)

    async def test_36_connection_welcome_sent_once_per_enable(self):
        from types import SimpleNamespace
        conn_id = "welcome-conn"

        def conn(enabled):
            return SimpleNamespace(
                id=conn_id,
                user=SimpleNamespace(id=OWNER_ID),
                user_chat_id=OWNER_ID,
                is_enabled=enabled,
            )

        await self.service.handle_business_connection(conn(True))
        self.assertEqual(self.bot.send_message.await_count, 1)
        text = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("Бот подключён", text)
        self.assertIn("удалённые сообщения собеседника", text)
        self.assertIn("изменённые сообщения", text)
        self.assertIn("исчезающие фото, видео и голосовые", text)
        # The primary owner is the admin and always has access.
        self.assertIn("Подписка активна", text)
        self.assertIsNotNone(self.bot.send_message.await_args.kwargs["reply_markup"])

        # Repeated enabled update does not spam the welcome message.
        await self.service.handle_business_connection(conn(True))
        self.assertEqual(self.bot.send_message.await_count, 1)

        # Disabled -> enabled greets again; disabled alone sends nothing.
        await self.service.handle_business_connection(conn(False))
        self.assertEqual(self.bot.send_message.await_count, 1)
        await self.service.handle_business_connection(conn(True))
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_37_start_sends_main_menu_with_subscription_status(self):
        service = app.BusinessLogger(self.bot, self.db, OWNER_ID, bot_username="test_bot")
        start = make_message(165, sender_id=OWNER_ID, first_name="Владелец", text="/start")
        await service.handle_start(start)
        self.assertEqual(self.bot.send_message.await_count, 1)
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], OWNER_ID)
        self.assertIn("Dialog Safe", kwargs["text"])
        self.assertIn("бот для защиты ваших чатов", kwargs["text"])
        self.assertIn("✅ Подписка активна", kwargs["text"])
        self.assertNotIn("Подписка активна до", kwargs["text"])
        self.assertIn("Главное меню:", kwargs["text"])
        keyboard = kwargs["reply_markup"]
        rows = keyboard.inline_keyboard
        self.assertEqual(
            [[btn.text for btn in row] for row in rows],
            [
                ["💎 Продлить подписку"],
                ["🔥 Бесплатные дни"],
                ["👤 Мой профиль", "🆘 Поддержка"],
                ["♾ Исчезающие медиа"],
                ["🛠 Админ-панель"],
            ],
        )
        self.assertEqual(
            [btn.callback_data for row in rows for btn in row],
            [
                "sub:menu", "free:menu", "profile:menu", "support:menu",
                "media:info", "adm:menu",
            ],
        )
        all_text = " ".join(btn.text for row in rows for btn in row)
        self.assertNotIn("Команды", all_text)
        self.assertNotIn("Шаблоны", all_text)
        self.assertNotIn("Настройки", all_text)

        # A new user gets a one-time 7-day trial and sees it in the /start menu.
        self.bot.send_message.reset_mock()
        now = int(time.time())
        stranger = make_message(166, sender_id=333, first_name="Друг", text="/start", chat_id=333)
        await service.handle_start(stranger)
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 333)
        self.assertIn("Вам активирован бесплатный доступ на <b>7 дней</b>", kwargs["text"])
        self.assertIn("✅ Подписка активна до", kwargs["text"])
        self.assertNotIn("⏳ Подписка не активна", kwargs["text"])
        sub = await self.db.get_subscription(333)
        self.assertIsNotNone(sub)
        self.assertGreaterEqual(sub["paid_until"], now + 7 * 86400)
        self.assertLessEqual(sub["paid_until"], int(time.time()) + 7 * 86400)
        # Non-admin main menu does not contain the admin panel button.
        stranger_rows = kwargs["reply_markup"].inline_keyboard
        self.assertNotIn(
            "adm:menu",
            [btn.callback_data for row in stranger_rows for btn in row],
        )

    async def test_38_subscription_prices(self):
        plans = app.SUBSCRIPTION_PLANS
        self.assertEqual([p.stars for p in plans.values()], [69, 190, 360, 687])
        self.assertEqual([p.days for p in plans.values()], [30, 90, 180, 365])
        self.assertEqual(
            [p.button_text for p in plans.values()],
            [
                "1 месяц — 69 Stars",
                "3 месяца — 190 Stars (~8%)",
                "6 месяцев — 360 Stars (~13%)",
                "1 год — 687 Stars (~17%)",
            ],
        )
        # Discounts compared to the base 69 Stars/month price.
        self.assertAlmostEqual(190 / (69 * 3), 0.918, places=3)
        self.assertAlmostEqual(360 / (69 * 6), 0.870, places=3)
        self.assertAlmostEqual(687 / (69 * 12), 0.830, places=3)

    async def test_39_subscription_menu_keyboard(self):
        from types import SimpleNamespace
        callback = SimpleNamespace(
            data="sub:menu",
            from_user=SimpleNamespace(id=OWNER_ID),
            message=SimpleNamespace(chat=SimpleNamespace(id=OWNER_ID), message_id=50),
            answer=AsyncMock(),
        )
        # "Продлить подписку" opens payment method selection first.
        await self.service.handle_callback_query(callback)
        callback.answer.assert_awaited_once()
        kwargs = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], OWNER_ID)
        self.assertEqual(kwargs["message_id"], 50)
        self.assertEqual(kwargs["text"], "💎 <b>Продление подписки</b>\n\nВыберите способ оплаты:")
        rows = kwargs["reply_markup"].inline_keyboard
        self.assertEqual([row[0].text for row in rows], ["⭐ Telegram Stars", "↩ Назад"])
        self.assertEqual([row[0].callback_data for row in rows], ["sub:stars", "menu:main"])

        # Telegram Stars opens the tariff screen.
        self.bot.edit_message_text.reset_mock()
        callback.data = "sub:stars"
        await self.service.handle_callback_query(callback)
        kwargs = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(kwargs["text"], "⭐ Способ оплаты: Telegram Stars\n\nВыберите тариф:")
        rows = kwargs["reply_markup"].inline_keyboard
        self.assertEqual([row[0].text for row in rows], [
            "1 месяц — 69 Stars",
            "3 месяца — 190 Stars (~8%)",
            "6 месяцев — 360 Stars (~13%)",
            "1 год — 687 Stars (~17%)",
            "↩ Назад",
        ])
        self.assertEqual([row[0].callback_data for row in rows], [
            "sub:buy:1m", "sub:buy:3m", "sub:buy:6m", "sub:buy:12m", "sub:menu",
        ])

        # "Назад" on the tariff screen returns to payment method selection.
        self.bot.edit_message_text.reset_mock()
        callback.data = "sub:menu"
        await self.service.handle_callback_query(callback)
        kwargs = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(kwargs["text"], "💎 <b>Продление подписки</b>\n\nВыберите способ оплаты:")
        self.assertEqual(
            [row[0].callback_data for row in kwargs["reply_markup"].inline_keyboard],
            ["sub:stars", "menu:main"],
        )

        # Legacy sub:back returns to the main menu.
        self.bot.edit_message_text.reset_mock()
        callback.data = "sub:back"
        await self.service.handle_callback_query(callback)
        kwargs = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Dialog Safe", kwargs["text"])
        self.assertIn("Подписка активна", kwargs["text"])
        self.assertIn("Главное меню:", kwargs["text"])
        self.assertEqual(
            kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "sub:menu"
        )

    async def test_40_buy_tariff_sends_stars_invoice(self):
        from types import SimpleNamespace
        from aiogram.types import LabeledPrice
        callback = SimpleNamespace(
            data="sub:buy:3m",
            from_user=SimpleNamespace(id=333),
            message=SimpleNamespace(chat=SimpleNamespace(id=333), message_id=51),
            answer=AsyncMock(),
        )
        await self.service.handle_callback_query(callback)
        callback.answer.assert_awaited_once()
        kwargs = self.bot.send_invoice.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 333)
        self.assertEqual(kwargs["currency"], "XTR")
        self.assertEqual(kwargs["provider_token"], "")
        self.assertEqual(kwargs["payload"], "sub:3m:333")
        self.assertEqual(kwargs["prices"], [LabeledPrice(label="3 месяца", amount=190)])
        self.assertIn("3 месяца", kwargs["title"])

    async def test_41_pre_checkout_query_validation(self):
        from types import SimpleNamespace
        good = SimpleNamespace(
            id="pcq-1", from_user=SimpleNamespace(id=333), currency="XTR",
            total_amount=69, invoice_payload="sub:1m:333",
        )
        await self.service.handle_pre_checkout_query(good)
        self.bot.answer_pre_checkout_query.assert_awaited_once_with("pcq-1", ok=True)

        self.bot.answer_pre_checkout_query.reset_mock()
        bad_amount = SimpleNamespace(
            id="pcq-2", from_user=SimpleNamespace(id=333), currency="XTR",
            total_amount=1, invoice_payload="sub:1m:333",
        )
        await self.service.handle_pre_checkout_query(bad_amount)
        kwargs = self.bot.answer_pre_checkout_query.await_args.kwargs
        self.assertEqual(self.bot.answer_pre_checkout_query.await_args.args, ("pcq-2",))
        self.assertFalse(kwargs["ok"])
        self.assertIn("error_message", kwargs)

        self.bot.answer_pre_checkout_query.reset_mock()
        bad_user = SimpleNamespace(
            id="pcq-3", from_user=SimpleNamespace(id=444), currency="XTR",
            total_amount=69, invoice_payload="sub:1m:333",
        )
        await self.service.handle_pre_checkout_query(bad_user)
        self.assertFalse(self.bot.answer_pre_checkout_query.await_args.kwargs["ok"])

    async def test_42_successful_payment_activates_and_extends_subscription(self):
        from types import SimpleNamespace
        friend_id = 333
        # 1 month: 30 days from now.
        now = 1_800_000_000
        paid_until, credited = await self.db.add_subscription_payment(
            user_id=friend_id, plan_id="1m", stars=69, days=30,
            charge_id="charge-1", now=now,
        )
        self.assertTrue(credited)
        self.assertEqual(paid_until, now + 30 * 86400)
        # Renewal before expiry extends the current period instead of resetting it.
        paid_until2, credited2 = await self.db.add_subscription_payment(
            user_id=friend_id, plan_id="3m", stars=190, days=90,
            charge_id="charge-2", now=now + 86400,
        )
        self.assertTrue(credited2)
        self.assertEqual(paid_until2, now + 30 * 86400 + 90 * 86400)
        # Duplicate charge_id is ignored (Telegram retry).
        paid_until3, credited3 = await self.db.add_subscription_payment(
            user_id=friend_id, plan_id="3m", stars=190, days=90,
            charge_id="charge-2", now=now + 2 * 86400,
        )
        self.assertFalse(credited3)
        self.assertEqual(paid_until3, paid_until2)

        # Handler flow: successful_payment message.
        self.bot.send_message.reset_mock()
        payment_msg = make_message(
            170, sender_id=friend_id, first_name="Друг", chat_id=friend_id,
            successful_payment={
                "currency": "XTR", "total_amount": 69,
                "invoice_payload": f"sub:1m:{friend_id}",
                "telegram_payment_charge_id": "charge-3",
                "provider_payment_charge_id": "",
            },
        )
        await self.service.handle_successful_payment(payment_msg)
        row = await self.db.get_subscription(friend_id)
        self.assertIsNotNone(row)
        self.assertGreater(row["paid_until"], paid_until2)
        self.assertEqual(self.bot.send_message.await_count, 2)  # payer + admin
        payer_msg = self.bot.send_message.await_args_list[0].kwargs
        self.assertEqual(payer_msg["chat_id"], friend_id)
        self.assertIn("Оплата прошла", payer_msg["text"])
        self.assertIn("69 ⭐", payer_msg["text"])
        self.assertIn("Подписка активна до", payer_msg["text"])
        admin_msg = self.bot.send_message.await_args_list[1].kwargs
        self.assertEqual(admin_msg["chat_id"], OWNER_ID)
        self.assertIn("Новый платёж", admin_msg["text"])
        self.assertIn("Баланс бота: <b>321</b> Stars", admin_msg["text"])
        # Idempotent: same telegram_payment_charge_id is not credited twice.
        self.bot.send_message.reset_mock()
        await self.service.handle_successful_payment(payment_msg)
        self.assertEqual(self.bot.send_message.await_count, 0)
        row2 = await self.db.get_subscription(friend_id)
        self.assertEqual(row2["paid_until"], row["paid_until"])

    async def test_43_expired_friend_gets_no_content_and_is_notified_once(self):
        from types import SimpleNamespace
        friend_id = 666
        friend_conn = "friend-conn-expired"
        await self.service.handle_business_connection(SimpleNamespace(
            id=friend_conn, user=SimpleNamespace(id=friend_id),
            user_chat_id=friend_id, is_enabled=True,
        ))
        self.bot.send_message.reset_mock()

        # Incoming message is still archived for future deletions.
        await self.service.handle_business_message(
            make_message(180, text="секрет", business_connection_id=friend_conn)
        )
        self.assertIsNotNone(await self.db.get_message(CHAT_ID, 180))

        # Edit notification is blocked, one expiry notice is sent.
        await self.service.handle_business_message(
            make_message(181, text="было", business_connection_id=friend_conn)
        )
        await self.service.handle_edited_business_message(
            make_message(181, text="стало", business_connection_id=friend_conn)
        )
        self.assertEqual(self.bot.send_message.await_count, 1)
        notice = self.bot.send_message.await_args.kwargs
        self.assertEqual(notice["chat_id"], friend_id)
        self.assertIn("Подписка не активна", notice["text"])
        self.assertNotIn("стало", notice["text"])

        # Deletion notification is blocked too, and the notice is rate-limited.
        deleted = BusinessMessagesDeleted.model_validate({
            "business_connection_id": friend_conn,
            "chat": {"id": CHAT_ID, "type": "private", "first_name": "Иван"},
            "message_ids": [180],
        })
        await self.service.handle_deleted_business_messages(deleted)
        self.assertEqual(self.bot.send_message.await_count, 1)
        row = await self.db.get_message(CHAT_ID, 180)
        self.assertEqual(row["is_deleted"], 1)

        # After payment access is restored and new deletions notify again.
        await self.db.add_subscription_payment(
            user_id=friend_id, plan_id="1m", stars=69, days=30, charge_id="friend-43",
        )
        await self.service.handle_business_message(
            make_message(182, text="после оплаты", business_connection_id=friend_conn)
        )
        deleted2 = BusinessMessagesDeleted.model_validate({
            "business_connection_id": friend_conn,
            "chat": {"id": CHAT_ID, "type": "private", "first_name": "Иван"},
            "message_ids": [182],
        })
        await self.service.handle_deleted_business_messages(deleted2)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertIn("после оплаты", self.bot.send_message.await_args.kwargs["text"])

    async def test_44_expired_friend_reply_to_disappearing_media_blocked(self):
        from types import SimpleNamespace
        friend_id = 777
        friend_conn = "friend-conn-expired-media"
        await self.service.handle_business_connection(SimpleNamespace(
            id=friend_conn, user=SimpleNamespace(id=friend_id),
            user_chat_id=friend_id, is_enabled=True,
        ))
        self.bot.send_message.reset_mock()
        original = media_message(190, "photo")
        reply = make_message(
            191, sender_id=friend_id, first_name="Друг", text=".",
            reply_to=original, business_connection_id=friend_conn, chat_id=INTERLOCUTOR_ID,
        )
        await self.service.handle_business_message(reply)
        self.bot.send_photo.assert_not_awaited()
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertIn("Подписка не активна", self.bot.send_message.await_args.kwargs["text"])
        # Replied media is still archived.
        self.assertIsNotNone(await self.db.get_message(CHAT_ID, 190))


    async def test_45_admin_grant_helpers(self):
        self.assertEqual(list(app.ADMIN_GRANT_PLANS), ["1m", "3m", "forever"])
        self.assertEqual(
            [p.title for p in app.ADMIN_GRANT_PLANS.values()],
            ["1 месяц", "3 месяца", "Навсегда"],
        )
        self.assertEqual(
            [p.days for p in app.ADMIN_GRANT_PLANS.values()], [30, 90, 0]
        )
        self.assertEqual(
            [p.forever for p in app.ADMIN_GRANT_PLANS.values()],
            [False, False, True],
        )
        self.assertEqual(
            [p.button_text for p in app.ADMIN_GRANT_PLANS.values()],
            ["📅 1 месяц", "📅 3 месяца", "♾ Навсегда"],
        )
        self.assertEqual(app.parse_telegram_user_id(" 123456 "), 123456)
        for bad in [None, "", "abc", "-5", "0", "12 34", "١٢٣", "1.5", "9" * 30]:
            self.assertIsNone(app.parse_telegram_user_id(bad), bad)
        parsed = app.parse_admin_grant_payload("adm:plan:333:forever")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], 333)
        self.assertEqual(parsed[1].id, "forever")
        self.assertEqual(app.parse_admin_grant_payload("adm:plan:333:1m")[0], 333)
        for bad in [
            None, "", "adm:cancel", "sub:buy:1m", "adm:plan:0:1m",
            "adm:plan:333:5y", "adm:plan:333", "adm:plan:333:1m:extra",
        ]:
            self.assertIsNone(app.parse_admin_grant_payload(bad), bad)
        # Lifetime status has priority over any date and never shows as expired.
        self.assertEqual(
            app.format_subscription_line(333, 0, lifetime=True, now=100),
            "💎 Подписка активна навсегда",
        )
        self.assertEqual(
            app.format_subscription_line(333, 50, lifetime=True, now=100),
            "💎 Подписка активна навсегда",
        )
        self.assertEqual(
            app.format_subscription_line(333, 0, lifetime=False, now=100),
            "💎 Подписка не активна",
        )

    async def test_46_grant_subscription_db(self):
        now = 1_800_000_000
        # 1 month from now.
        paid_until, lifetime = await self.db.grant_subscription(
            user_id=333, plan_id="1m", days=30, now=now,
        )
        self.assertEqual((paid_until, lifetime), (now + 30 * 86400, False))
        # A timed grant extends the active period instead of resetting it.
        paid_until2, lifetime2 = await self.db.grant_subscription(
            user_id=333, plan_id="3m", days=90, now=now + 86400,
        )
        self.assertEqual((paid_until2, lifetime2), (now + 120 * 86400, False))
        # An expired subscription starts counting from now.
        await self.db.grant_subscription(
            user_id=334, plan_id="1m", days=30, now=now,
        )
        paid_until3, lifetime3 = await self.db.grant_subscription(
            user_id=334, plan_id="1m", days=30, now=now + 31 * 86400,
        )
        self.assertEqual((paid_until3, lifetime3), (now + 61 * 86400, False))
        # Forever sets lifetime=1, paid_until=0.
        paid_until4, lifetime4 = await self.db.grant_subscription(
            user_id=334, plan_id="forever", forever=True, now=now + 32 * 86400,
        )
        self.assertEqual((paid_until4, lifetime4), (0, True))
        row = await self.db.get_subscription(334)
        self.assertEqual(row["lifetime"], 1)
        self.assertEqual(row["paid_until"], 0)
        # A later timed grant does not downgrade forever.
        paid_until5, lifetime5 = await self.db.grant_subscription(
            user_id=334, plan_id="1m", days=30, now=now + 33 * 86400,
        )
        self.assertEqual((paid_until5, lifetime5), (0, True))
        # A payment also does not downgrade forever.
        paid_until6, credited = await self.db.add_subscription_payment(
            user_id=334, plan_id="1m", stars=69, days=30,
            charge_id="lifetime-payment", now=now + 34 * 86400,
        )
        self.assertTrue(credited)
        self.assertEqual(paid_until6, 0)
        row = await self.db.get_subscription(334)
        self.assertEqual(row["lifetime"], 1)
        self.assertEqual(row["paid_until"], 0)

    async def test_47_admin_grant_command_by_id(self):
        # Non-admin cannot use /grant.
        stranger = make_message(
            200, sender_id=333, first_name="Друг", text="/grant 444", chat_id=333,
        )
        await self.service.handle_grant_command(stranger)
        self.bot.send_message.assert_not_awaited()

        # /grant <id> immediately shows the 1 month / 3 months / forever menu.
        cmd = make_message(
            201, sender_id=OWNER_ID, first_name="Владелец",
            text="/grant 333", chat_id=OWNER_ID,
        )
        await self.service.handle_grant_command(cmd)
        self.assertEqual(self.bot.send_message.await_count, 1)
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], OWNER_ID)
        self.assertIn("Выдача подписки", kwargs["text"])
        self.assertIn("333", kwargs["text"])
        self.assertIn("Подписка не активна", kwargs["text"])
        rows = kwargs["reply_markup"].inline_keyboard
        self.assertEqual(
            [row[0].text for row in rows],
            ["📅 1 месяц", "📅 3 месяца", "♾ Навсегда", "↩ Отмена"],
        )
        self.assertEqual(
            [row[0].callback_data for row in rows],
            [
                "adm:plan:333:1m",
                "adm:plan:333:3m",
                "adm:plan:333:forever",
                "adm:cancel",
            ],
        )

        # /admin is an alias and also accepts an ID in the same message.
        self.bot.send_message.reset_mock()
        await self.service.handle_grant_command(make_message(
            202, sender_id=OWNER_ID, first_name="Владелец",
            text="/admin 444", chat_id=OWNER_ID,
        ))
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertIn("444", self.bot.send_message.await_args.kwargs["text"])

    async def test_48_admin_grant_asks_for_id(self):
        # Random text from a non-admin is ignored and does not start the flow.
        await self.service.handle_admin_grant_user_id(make_message(
            210, sender_id=333, first_name="Друг", text="444", chat_id=333,
        ))
        self.bot.send_message.assert_not_awaited()

        # /grant without arguments asks for the user ID.
        await self.service.handle_grant_command(make_message(
            211, sender_id=OWNER_ID, first_name="Владелец",
            text="/grant", chat_id=OWNER_ID,
        ))
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertIn("Введите Telegram ID", self.bot.send_message.await_args.kwargs["text"])

        # Invalid input keeps waiting and explains the format.
        await self.service.handle_admin_grant_user_id(make_message(
            212, sender_id=OWNER_ID, first_name="Владелец",
            text="abc", chat_id=OWNER_ID,
        ))
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertIn("Некорректный ID", self.bot.send_message.await_args.kwargs["text"])

        # Valid ID clears the pending state and shows the plan menu.
        await self.service.handle_admin_grant_user_id(make_message(
            213, sender_id=OWNER_ID, first_name="Владелец",
            text=" 444 ", chat_id=OWNER_ID,
        ))
        self.assertEqual(self.bot.send_message.await_count, 3)
        last = self.bot.send_message.await_args.kwargs
        self.assertIn("444", last["text"])
        self.assertEqual(
            last["reply_markup"].inline_keyboard[0][0].callback_data,
            "adm:plan:444:1m",
        )

        # The next text message is not treated as another ID.
        await self.service.handle_admin_grant_user_id(make_message(
            214, sender_id=OWNER_ID, first_name="Владелец",
            text="555", chat_id=OWNER_ID,
        ))
        self.assertEqual(self.bot.send_message.await_count, 3)

        # /cancel clears the pending state.
        await self.service.handle_grant_command(make_message(
            215, sender_id=OWNER_ID, first_name="Владелец",
            text="/grant", chat_id=OWNER_ID,
        ))
        await self.service.handle_cancel_command(make_message(
            216, sender_id=OWNER_ID, first_name="Владелец",
            text="/cancel", chat_id=OWNER_ID,
        ))
        self.assertIn("отменена", self.bot.send_message.await_args.kwargs["text"])
        count_before = self.bot.send_message.await_count
        await self.service.handle_admin_grant_user_id(make_message(
            217, sender_id=OWNER_ID, first_name="Владелец",
            text="555", chat_id=OWNER_ID,
        ))
        self.assertEqual(self.bot.send_message.await_count, count_before)

    async def test_49_admin_grant_callbacks(self):
        from types import SimpleNamespace

        def make_callback(data, user_id=OWNER_ID):
            return SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=user_id),
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=OWNER_ID), message_id=60,
                ),
                answer=AsyncMock(),
            )

        target_id = 333
        # Non-admin cannot press the admin buttons.
        forbidden = make_callback(f"adm:plan:{target_id}:1m", user_id=target_id)
        await self.service.handle_admin_callback(forbidden)
        forbidden.answer.assert_awaited_once_with("Недоступно.", show_alert=True)
        self.assertIsNone(await self.db.get_subscription(target_id))
        self.bot.send_message.assert_not_awaited()

        # 1 month: recipient is notified and admin sees confirmation.
        cb = make_callback(f"adm:plan:{target_id}:1m")
        await self.service.handle_admin_callback(cb)
        cb.answer.assert_awaited_once_with()
        row = await self.db.get_subscription(target_id)
        self.assertEqual(row["lifetime"], 0)
        self.assertGreater(row["paid_until"], int(time.time()))
        first_until = row["paid_until"]
        self.assertEqual(self.bot.send_message.await_count, 1)
        recipient = self.bot.send_message.await_args.kwargs
        self.assertEqual(recipient["chat_id"], target_id)
        self.assertIn("Вам активирована подписка", recipient["text"])
        self.assertIn("1 месяц", recipient["text"])
        self.assertIn("Подписка активна до", recipient["text"])
        self.assertEqual(
            recipient["reply_markup"].inline_keyboard[0][0].callback_data, "sub:menu"
        )
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["chat_id"], OWNER_ID)
        self.assertEqual(edit["message_id"], 60)
        self.assertIn("Подписка начислена", edit["text"])
        self.assertIn(str(target_id), edit["text"])
        self.assertIn("1 месяц", edit["text"])
        self.assertNotIn("не отправлено", edit["text"])
        self.assertTrue(await self.service._has_access(target_id))

        # 3 months: extends the active period by 90 days.
        self.bot.send_message.reset_mock()
        self.bot.edit_message_text.reset_mock()
        cb = make_callback(f"adm:plan:{target_id}:3m")
        await self.service.handle_admin_callback(cb)
        row2 = await self.db.get_subscription(target_id)
        self.assertEqual(row2["paid_until"], first_until + 90 * 86400)
        self.assertIn("3 месяца", self.bot.send_message.await_args.kwargs["text"])
        self.assertIn("3 месяца", self.bot.edit_message_text.await_args.kwargs["text"])

        # Forever: lifetime flag, no expiry date, access stays on.
        self.bot.send_message.reset_mock()
        self.bot.edit_message_text.reset_mock()
        cb = make_callback(f"adm:plan:{target_id}:forever")
        await self.service.handle_admin_callback(cb)
        row3 = await self.db.get_subscription(target_id)
        self.assertEqual(row3["lifetime"], 1)
        self.assertEqual(row3["paid_until"], 0)
        self.assertIn(
            "Подписка активна навсегда",
            self.bot.send_message.await_args.kwargs["text"],
        )
        self.assertIn(
            "Подписка активна навсегда",
            self.bot.edit_message_text.await_args.kwargs["text"],
        )
        self.assertEqual(await self.service._subscription_line(target_id), "💎 Подписка активна навсегда")
        self.assertTrue(await self.service._has_access(target_id))

        # A later timed grant does not downgrade forever.
        self.bot.send_message.reset_mock()
        self.bot.edit_message_text.reset_mock()
        cb = make_callback(f"adm:plan:{target_id}:1m")
        await self.service.handle_admin_callback(cb)
        row4 = await self.db.get_subscription(target_id)
        self.assertEqual(row4["lifetime"], 1)
        self.assertEqual(row4["paid_until"], 0)
        self.assertIn(
            "Подписка активна навсегда",
            self.bot.edit_message_text.await_args.kwargs["text"],
        )

        # If the recipient never started the bot, admin sees a warning.
        self.bot.send_message.reset_mock()
        self.bot.edit_message_text.reset_mock()
        self.bot.send_message.side_effect = RuntimeError("Forbidden: bot was blocked by the user")
        cb = make_callback("adm:plan:556:1m")
        await self.service.handle_admin_callback(cb)
        self.bot.send_message.side_effect = None
        self.assertIn(
            "Уведомление пользователю не отправлено",
            self.bot.edit_message_text.await_args.kwargs["text"],
        )
        self.assertIsNotNone(await self.db.get_subscription(556))

        # Cancel and stale buttons.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("adm:cancel")
        await self.service.handle_admin_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("отменена", edit["text"])
        self.assertEqual(
            edit["reply_markup"].inline_keyboard[0][0].callback_data, "sub:menu"
        )
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("adm:plan:bad")
        await self.service.handle_admin_callback(cb)
        self.assertTrue(cb.answer.await_args.kwargs["show_alert"])
        self.bot.edit_message_text.assert_not_awaited()

    async def test_50_lifetime_grant_restores_access_and_notifications(self):
        from types import SimpleNamespace
        friend_id = 888
        friend_conn = "friend-conn-lifetime"
        await self.service.handle_business_connection(SimpleNamespace(
            id=friend_conn, user=SimpleNamespace(id=friend_id),
            user_chat_id=friend_id, is_enabled=True,
        ))
        self.bot.send_message.reset_mock()
        await self.db.grant_subscription(
            user_id=friend_id, plan_id="forever", forever=True,
        )
        self.assertTrue(await self.service._has_access(friend_id))
        await self.service.handle_start(make_message(
            220, sender_id=friend_id, first_name="Друг",
            text="/start", chat_id=friend_id,
        ))
        self.assertIn(
            "Подписка активна навсегда",
            self.bot.send_message.await_args.kwargs["text"],
        )
        self.bot.send_message.reset_mock()

        await self.service.handle_business_message(
            make_message(221, text="секрет", business_connection_id=friend_conn)
        )
        deleted = BusinessMessagesDeleted.model_validate({
            "business_connection_id": friend_conn,
            "chat": {"id": CHAT_ID, "type": "private", "first_name": "Иван"},
            "message_ids": [221],
        })
        await self.service.handle_deleted_business_messages(deleted)
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"], friend_id)
        self.assertIn("секрет", self.bot.send_message.await_args.kwargs["text"])

    async def test_51_subscription_lifetime_migration(self):
        import pathlib
        import sqlite3
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = str(pathlib.Path(tmp) / "old.db")
            old_conn = sqlite3.connect(path)
            old_conn.execute(
                "CREATE TABLE subscriptions ("
                "user_id INTEGER PRIMARY KEY, "
                "paid_until INTEGER NOT NULL DEFAULT 0, "
                "updated_at INTEGER NOT NULL)"
            )
            old_conn.execute("INSERT INTO subscriptions VALUES (333, 0, 1)")
            old_conn.commit()
            old_conn.close()

            db = app.Database(path)
            await db.connect()
            try:
                row = await db.get_subscription(333)
                self.assertEqual(row["lifetime"], 0)
                paid_until, lifetime = await db.grant_subscription(
                    user_id=333, plan_id="forever", forever=True,
                )
                self.assertEqual((paid_until, lifetime), (0, True))
                row = await db.get_subscription(333)
                self.assertEqual(row["lifetime"], 1)
            finally:
                await db.close()


    async def test_52_menu_sections_and_back_navigation(self):
        from types import SimpleNamespace

        def make_callback(data, user_id=OWNER_ID):
            return SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=user_id),
                message=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=70),
                answer=AsyncMock(),
            )

        # Free days: referral link only, no channel boost.
        cb = make_callback("free:menu", user_id=333)
        await self.service.handle_menu_callback(cb)
        cb.answer.assert_awaited_once_with()
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["chat_id"], 333)
        self.assertIn("Бесплатные дни", edit["text"])
        self.assertIn("https://t.me/test_bot?start=ref_333", edit["text"])
        self.assertNotIn("буст", edit["text"].lower())
        rows = edit["reply_markup"].inline_keyboard
        self.assertEqual([row[0].text for row in rows], ["👥 Пригласить друга", "↩ Назад"])
        self.assertIn("https://t.me/share/url?", rows[0][0].url)
        self.assertIn("ref_333", rows[0][0].url)
        self.assertEqual(rows[1][0].callback_data, "menu:main")

        # Without a known bot username the link/share button is omitted.
        no_username_service = app.BusinessLogger(self.bot, self.db, OWNER_ID)
        self.assertIsNone(no_username_service._referral_link(333))
        kb = app.build_free_days_keyboard(None)
        self.assertEqual(
            [row[0].callback_data for row in kb.inline_keyboard], ["menu:main"]
        )

        # Support screen.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("support:menu", user_id=333)
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Поддержка", edit["text"])
        self.assertIn(f"tg://user?id={OWNER_ID}", edit["text"])
        self.assertEqual(
            edit["reply_markup"].inline_keyboard[0][0].callback_data, "menu:main"
        )

        # Disappearing media info.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("media:info", user_id=333)
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Исчезающие медиа", edit["text"])
        self.assertIn("ответьте на него", edit["text"])
        self.assertEqual(
            edit["reply_markup"].inline_keyboard[0][0].callback_data, "menu:main"
        )

        # Back to the main menu.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("menu:main", user_id=333)
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Dialog Safe", edit["text"])
        self.assertIn("⏳ Подписка не активна", edit["text"])
        self.assertEqual(
            [
                btn.callback_data
                for row in edit["reply_markup"].inline_keyboard
                for btn in row
            ],
            ["sub:menu", "free:menu", "profile:menu", "support:menu", "media:info"],
        )

        # Status formatters: active / expired / lifetime.
        self.assertTrue(
            app.format_main_menu_status(333, 3000, owner_id=OWNER_ID, now=2000)
            .startswith("✅ Подписка активна до ")
        )
        self.assertTrue(
            app.format_main_menu_status(333, 1000, owner_id=OWNER_ID, now=2000)
            .startswith("⏳ Подписка истекла ")
        )
        self.assertEqual(
            app.format_main_menu_status(333, 0, owner_id=OWNER_ID, lifetime=True),
            "✅ Подписка активна навсегда",
        )

    async def test_53_referral_bonus_and_new_user_trial(self):
        now = int(time.time())
        # First-ever /start gives the referrer a 7-day trial.
        await self.service.handle_start(make_message(
            299, sender_id=444, first_name="Реферер", text="/start", chat_id=444,
        ))
        row = await self.db.get_subscription(444)
        self.assertIsNotNone(row)
        self.assertEqual(row["lifetime"], 0)
        self.assertGreaterEqual(row["paid_until"], now + 7 * 86400)
        self.assertLessEqual(row["paid_until"], int(time.time()) + 7 * 86400)
        self.assertIn(
            "Вам активирован бесплатный доступ на <b>7 дней</b>",
            self.bot.send_message.await_args.kwargs["text"],
        )
        first_until = row["paid_until"]
        self.bot.send_message.reset_mock()

        # New user 333 starts via 444's referral link -> 333 gets 7-day trial
        # and 444 gets +1 referral day.
        await self.service.handle_start(make_message(
            300, sender_id=333, first_name="Новичок", text="/start ref_444", chat_id=333,
        ))
        row = await self.db.get_subscription(444)
        self.assertEqual(row["paid_until"], first_until + 86400)
        invitee_sub = await self.db.get_subscription(333)
        self.assertIsNotNone(invitee_sub)
        self.assertGreaterEqual(invitee_sub["paid_until"], now + 7 * 86400)
        self.assertLessEqual(invitee_sub["paid_until"], int(time.time()) + 7 * 86400)
        invitee_until = invitee_sub["paid_until"]
        by_chat = {
            call.kwargs["chat_id"]: call.kwargs
            for call in self.bot.send_message.await_args_list
        }
        self.assertIn("Dialog Safe", by_chat[333]["text"])
        self.assertIn("7 дней", by_chat[333]["text"])
        self.assertIn("Новый друг по вашей ссылке", by_chat[444]["text"])
        self.assertIn("+1 день", by_chat[444]["text"])
        self.assertIn("Подписка активна до", by_chat[444]["text"])
        self.assertEqual(
            by_chat[444]["reply_markup"].inline_keyboard[0][0].callback_data,
            "sub:menu",
        )

        # Repeated start by the same user gives neither a second trial nor a bonus.
        self.bot.send_message.reset_mock()
        await self.service.handle_start(make_message(
            301, sender_id=333, first_name="Новичок", text="/start ref_444", chat_id=333,
        ))
        row = await self.db.get_subscription(444)
        self.assertEqual(row["paid_until"], first_until + 86400)
        self.assertEqual(
            (await self.db.get_subscription(333))["paid_until"], invitee_until
        )
        self.assertNotIn(
            "Вам активирован бесплатный доступ",
            self.bot.send_message.await_args.kwargs["text"],
        )
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"], 333)

        # Existing user starting via a referral link earns nothing for the referrer.
        self.bot.send_message.reset_mock()
        await self.service.handle_start(make_message(
            302, sender_id=444, first_name="Реферер", text="/start ref_333", chat_id=444,
        ))
        self.assertEqual((await self.db.get_subscription(333))["paid_until"], invitee_until)
        self.assertEqual(self.bot.send_message.await_count, 1)

        # Self-referral is ignored: 555 still gets only the normal 7-day trial.
        self.bot.send_message.reset_mock()
        await self.service.handle_start(make_message(
            303, sender_id=555, first_name="Хитрец", text="/start ref_555", chat_id=555,
        ))
        sub555 = await self.db.get_subscription(555)
        self.assertIsNotNone(sub555)
        self.assertGreaterEqual(sub555["paid_until"], now + 7 * 86400)
        self.assertLessEqual(sub555["paid_until"], int(time.time()) + 7 * 86400)

        # Malformed / non-numeric referral payloads are ignored, but trial works.
        self.bot.send_message.reset_mock()
        await self.service.handle_start(make_message(
            304, sender_id=666, first_name="Друг", text="/start ref_abc", chat_id=666,
        ))
        sub666 = await self.db.get_subscription(666)
        self.assertIsNotNone(sub666)
        self.assertLessEqual(sub666["paid_until"], int(time.time()) + 7 * 86400)

        # A referrer with a lifetime subscription keeps it after a referral;
        # the invited user still gets the 7-day trial.
        await self.db.grant_subscription(user_id=777, plan_id="forever", forever=True)
        await self.service.handle_start(make_message(
            305, sender_id=778, first_name="Друг2", text="/start ref_777", chat_id=778,
        ))
        row = await self.db.get_subscription(777)
        self.assertEqual(row["lifetime"], 1)
        self.assertEqual(row["paid_until"], 0)
        invited = await self.db.get_subscription(778)
        self.assertIsNotNone(invited)
        self.assertLessEqual(invited["paid_until"], int(time.time()) + 7 * 86400)

    async def test_54_profile_stats_and_wipe(self):
        from types import SimpleNamespace

        await self.db.save_connection(SimpleNamespace(
            id=CONN_ID,
            user=SimpleNamespace(id=OWNER_ID),
            user_chat_id=OWNER_ID,
            is_enabled=True,
        ))
        await self.service.handle_business_message(make_message(400, text="исчезнет"))
        await self.service.handle_business_message(media_message(401, "photo", caption="фото"))
        await self.service.handle_business_message(make_message(
            402, sender_id=OWNER_ID, first_name="Владелец", text="ответ",
        ))
        self.bot.send_message.reset_mock()
        await self.service.handle_deleted_business_messages(deleted_update(CHAT_ID, [400]))
        # The owner is admin: notification sent, no subscription prompt.
        self.assertEqual(self.bot.send_message.await_count, 1)
        self.bot.send_message.reset_mock()

        stats = await self.db.get_owner_stats(OWNER_ID)
        self.assertEqual(stats, {"saved_messages": 1, "saved_media": 1})

        def make_callback(data, user_id=OWNER_ID):
            return SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=user_id),
                message=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=80),
                answer=AsyncMock(),
            )

        cb = make_callback("profile:menu")
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Личный кабинет", edit["text"])
        self.assertIn(f"Учетный номер: <code>{OWNER_ID}</code>", edit["text"])
        self.assertIn("Подписка: Активна", edit["text"])
        self.assertIn("Спасенных сообщений: 1", edit["text"])
        self.assertIn("Сохраненных медиа: 1", edit["text"])
        rows = edit["reply_markup"].inline_keyboard
        self.assertEqual(
            [row[0].text for row in rows],
            [
                "📨 Использовать промокод",
                "💬 Мои переписки",
                "🗑 Удалить переписки",
                "↩ Назад",
            ],
        )
        self.assertEqual(
            [row[0].callback_data for row in rows],
            ["profile:promo", "profile:chats", "profile:wipe", "menu:main"],
        )

        # Wipe asks for confirmation first and does not delete anything yet.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("profile:wipe")
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Вы уверены?", edit["text"])
        self.assertEqual(
            [row[0].callback_data for row in edit["reply_markup"].inline_keyboard],
            ["profile:wipe_confirm", "profile:menu"],
        )
        self.assertIsNotNone(await self.db.get_message(CHAT_ID, 400))

        # Confirmation deletes all saved messages but keeps the subscription.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("profile:wipe_confirm")
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Переписки удалены", edit["text"])
        self.assertIn("Удалено сообщений: 3", edit["text"])
        self.assertIsNone(await self.db.get_message(CHAT_ID, 400))
        self.assertIsNone(await self.db.get_message(CHAT_ID, 401))
        self.assertIsNone(await self.db.get_message(CHAT_ID, 402))
        self.assertEqual(
            await self.db.get_owner_stats(OWNER_ID),
            {"saved_messages": 0, "saved_media": 0},
        )
        self.assertTrue(await self.service._has_access(OWNER_ID))

        # Another user's messages are untouched by the owner's wipe.
        other_conn = "other-conn"
        await self.db.save_connection(SimpleNamespace(
            id=other_conn,
            user=SimpleNamespace(id=333),
            user_chat_id=333,
            is_enabled=True,
        ))
        await self.db.grant_subscription(user_id=333, plan_id="1m", days=30)
        await self.service.handle_business_message(make_message(
            410, text="чужие данные", business_connection_id=other_conn,
        ))
        self.assertEqual(await self.db.delete_owner_messages(OWNER_ID), 0)
        self.assertIsNotNone(await self.db.get_message(CHAT_ID, 410))

    async def test_55_promo_codes(self):
        from types import SimpleNamespace

        now = 4_000_000_000
        await self.db.create_promo_code(code="safe7", days=7, max_uses=2, now=now)
        status, paid_until, lifetime, days = await self.db.redeem_promo_code(
            " SAFE7 ", 333, now=now
        )
        self.assertEqual(
            (status, paid_until, lifetime, days), ("ok", now + 7 * 86400, False, 7)
        )
        status, *_ = await self.db.redeem_promo_code("SAFE7", 333, now=now)
        self.assertEqual(status, "already")
        status, paid_until, lifetime, days = await self.db.redeem_promo_code(
            "safe7", 444, now=now
        )
        self.assertEqual((status, lifetime, days), ("ok", False, 7))
        status, *_ = await self.db.redeem_promo_code("safe7", 555, now=now)
        self.assertEqual(status, "exhausted")
        status, *_ = await self.db.redeem_promo_code("UNKNOWN", 555, now=now)
        self.assertEqual(status, "not_found")

        # A timed promo extends the current active period.
        row = await self.db.get_subscription(333)
        self.assertEqual(row["paid_until"], now + 7 * 86400)
        await self.db.create_promo_code(code="PLUS3", days=3, now=now)
        status, paid_until, lifetime, days = await self.db.redeem_promo_code(
            "PLUS3", 333, now=now + 86400
        )
        self.assertEqual(status, "ok")
        self.assertEqual(paid_until, now + 10 * 86400)
        self.assertFalse(lifetime)

        # A lifetime promo, and a lifetime user is never downgraded by a timed promo.
        await self.db.create_promo_code(code="FOREVER", lifetime=True, max_uses=1, now=now)
        status, paid_until, lifetime, days = await self.db.redeem_promo_code(
            "forever", 666, now=now
        )
        self.assertEqual((status, paid_until, lifetime, days), ("ok", 0, True, 0))
        await self.db.create_promo_code(code="WEEK", days=7, now=now)
        status, paid_until, lifetime, days = await self.db.redeem_promo_code(
            "WEEK", 666, now=now
        )
        self.assertEqual((status, paid_until, lifetime), ("ok", 0, True))

        # Handler: only the admin can create promo codes.
        self.bot.send_message.reset_mock()
        await self.service.handle_promo_command(make_message(
            500, sender_id=333, first_name="Друг", text="/promo HACK 30", chat_id=333,
        ))
        self.bot.send_message.assert_not_awaited()

        await self.service.handle_promo_command(make_message(
            501, sender_id=OWNER_ID, first_name="Владелец", text="/promo", chat_id=OWNER_ID,
        ))
        self.assertIn("/promo КОД СРОК", self.bot.send_message.await_args.kwargs["text"])

        self.bot.send_message.reset_mock()
        await self.service.handle_promo_command(make_message(
            502, sender_id=OWNER_ID, first_name="Владелец",
            text="/promo bad!code 7", chat_id=OWNER_ID,
        ))
        self.assertIn("Код должен состоять", self.bot.send_message.await_args.kwargs["text"])

        self.bot.send_message.reset_mock()
        await self.service.handle_promo_command(make_message(
            503, sender_id=OWNER_ID, first_name="Владелец",
            text="/promo GIFT 0", chat_id=OWNER_ID,
        ))
        self.assertIn("Срок: число дней", self.bot.send_message.await_args.kwargs["text"])

        self.bot.send_message.reset_mock()
        await self.service.handle_promo_command(make_message(
            504, sender_id=OWNER_ID, first_name="Владелец",
            text="/promo GIFT 5 3", chat_id=OWNER_ID,
        ))
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertIn("Промокод <code>GIFT</code> создан", kwargs["text"])
        self.assertIn("5 дн.", kwargs["text"])
        self.assertIn("<b>3</b>", kwargs["text"])

        # User flow: profile -> promo prompt -> send code -> bonus credited.
        def make_callback(data, user_id=333):
            return SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=user_id),
                message=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=90),
                answer=AsyncMock(),
            )

        self.bot.send_message.reset_mock()
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("profile:promo")
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Отправьте промокод", edit["text"])
        self.assertEqual(
            edit["reply_markup"].inline_keyboard[0][0].callback_data, "profile:menu"
        )
        self.assertIn(333, self.service._awaiting_promo_for)

        before = (await self.db.get_subscription(333))["paid_until"]
        await self.service.handle_admin_grant_user_id(make_message(
            505, sender_id=333, first_name="Друг", text=" gift ", chat_id=333,
        ))
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 333)
        self.assertIn("Промокод активирован", kwargs["text"])
        self.assertIn("+5 дн.", kwargs["text"])
        self.assertEqual(
            (await self.db.get_subscription(333))["paid_until"], before + 5 * 86400
        )
        self.assertNotIn(333, self.service._awaiting_promo_for)

        # The next text message is not treated as a promo code.
        self.bot.send_message.reset_mock()
        await self.service.handle_admin_grant_user_id(make_message(
            506, sender_id=333, first_name="Друг", text="GIFT", chat_id=333,
        ))
        self.bot.send_message.assert_not_awaited()

        # /cancel cancels promo input.
        cb = make_callback("profile:promo")
        await self.service.handle_menu_callback(cb)
        self.assertIn(333, self.service._awaiting_promo_for)
        await self.service.handle_cancel_command(make_message(
            507, sender_id=333, first_name="Друг", text="/cancel", chat_id=333,
        ))
        self.assertNotIn(333, self.service._awaiting_promo_for)
        self.assertIn("Ввод промокода отменён", self.bot.send_message.await_args.kwargs["text"])

    async def test_56_paysupport_and_terms(self):
        await self.service.handle_paysupport_command(make_message(
            600, sender_id=333, first_name="Друг", text="/paysupport", chat_id=333,
        ))
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], 333)
        self.assertIn("Поддержка", kwargs["text"])
        self.assertIn(f"tg://user?id={OWNER_ID}", kwargs["text"])
        self.assertEqual(
            kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "menu:main"
        )

        self.bot.send_message.reset_mock()
        await self.service.handle_terms_command(make_message(
            601, sender_id=333, first_name="Друг", text="/terms", chat_id=333,
        ))
        kwargs = self.bot.send_message.await_args.kwargs
        self.assertIn("Условия использования", kwargs["text"])
        self.assertIn("Telegram Stars", kwargs["text"])
        self.assertIn("Возврат", kwargs["text"])
        self.assertEqual(
            kwargs["reply_markup"].inline_keyboard[0][0].callback_data, "menu:main"
        )

    async def test_57_refund_command(self):
        charge_id = "charge-123"
        paid_until, credited = await self.db.add_subscription_payment(
            user_id=333, plan_id="1m", stars=69, days=30, charge_id=charge_id,
        )
        self.assertTrue(credited)

        # Non-admin cannot issue refunds.
        await self.service.handle_refund_command(make_message(
            700, sender_id=333, first_name="Друг",
            text=f"/refund {charge_id}", chat_id=333,
        ))
        self.bot.send_message.assert_not_awaited()
        self.bot.refund_star_payment.assert_not_awaited()

        # Usage and unknown charge.
        await self.service.handle_refund_command(make_message(
            701, sender_id=OWNER_ID, first_name="Владелец",
            text="/refund", chat_id=OWNER_ID,
        ))
        self.assertIn("/refund CHARGE_ID", self.bot.send_message.await_args.kwargs["text"])
        self.bot.send_message.reset_mock()
        await self.service.handle_refund_command(make_message(
            702, sender_id=OWNER_ID, first_name="Владелец",
            text="/refund nope", chat_id=OWNER_ID,
        ))
        self.assertIn("не найден", self.bot.send_message.await_args.kwargs["text"])

        # Successful refund notifies admin and buyer, keeps the subscription.
        self.bot.send_message.reset_mock()
        await self.service.handle_refund_command(make_message(
            703, sender_id=OWNER_ID, first_name="Владелец",
            text=f"/refund {charge_id}", chat_id=OWNER_ID,
        ))
        self.bot.refund_star_payment.assert_awaited_once_with(
            user_id=333, telegram_payment_charge_id=charge_id,
        )
        texts = {
            call.kwargs["chat_id"]: call.kwargs["text"]
            for call in self.bot.send_message.await_args_list
        }
        self.assertIn("Возврат выполнен", texts[OWNER_ID])
        self.assertIn(charge_id, texts[OWNER_ID])
        self.assertIn("69 Stars", texts[OWNER_ID])
        self.assertIn("Возврат Stars выполнен", texts[333])
        self.assertIsNotNone((await self.db.get_payment(charge_id))["refunded_at"])
        self.assertEqual((await self.db.get_subscription(333))["paid_until"], paid_until)

        # A repeated refund is rejected without calling Telegram again.
        self.bot.send_message.reset_mock()
        self.bot.refund_star_payment.reset_mock()
        await self.service.handle_refund_command(make_message(
            704, sender_id=OWNER_ID, first_name="Владелец",
            text=f"/refund {charge_id}", chat_id=OWNER_ID,
        ))
        self.bot.refund_star_payment.assert_not_awaited()
        self.assertIn("уже возвращён", self.bot.send_message.await_args.kwargs["text"])

        # Telegram error: the payment is not marked as refunded.
        await self.db.add_subscription_payment(
            user_id=444, plan_id="1m", stars=69, days=30, charge_id="charge-err",
        )
        self.bot.refund_star_payment.reset_mock()
        self.bot.refund_star_payment.side_effect = RuntimeError("telegram error")
        self.bot.send_message.reset_mock()
        await self.service.handle_refund_command(make_message(
            705, sender_id=OWNER_ID, first_name="Владелец",
            text="/refund charge-err", chat_id=OWNER_ID,
        ))
        self.assertIn(
            "Telegram не принял возврат", self.bot.send_message.await_args.kwargs["text"]
        )
        self.assertIsNone((await self.db.get_payment("charge-err"))["refunded_at"])

        # Telegram returns False: not marked either.
        self.bot.refund_star_payment.side_effect = None
        self.bot.refund_star_payment.return_value = False
        self.bot.send_message.reset_mock()
        await self.service.handle_refund_command(make_message(
            706, sender_id=OWNER_ID, first_name="Владелец",
            text="/refund charge-err", chat_id=OWNER_ID,
        ))
        self.assertIn(
            "не подтвердил возврат", self.bot.send_message.await_args.kwargs["text"]
        )
        self.assertIsNone((await self.db.get_payment("charge-err"))["refunded_at"])

    async def test_58_payment_refunded_at_migration(self):
        import pathlib
        import sqlite3
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = str(pathlib.Path(tmp) / "old_payments.db")
            old_conn = sqlite3.connect(path)
            old_conn.execute(
                "CREATE TABLE payments ("
                "charge_id TEXT PRIMARY KEY, "
                "user_id INTEGER NOT NULL, "
                "plan_id TEXT NOT NULL, "
                "stars INTEGER NOT NULL, "
                "days INTEGER NOT NULL, "
                "paid_until INTEGER NOT NULL, "
                "created_at INTEGER NOT NULL)"
            )
            old_conn.execute(
                "INSERT INTO payments VALUES ('old-charge', 333, '1m', 69, 30, 123, 1)"
            )
            old_conn.commit()
            old_conn.close()

            db = app.Database(path)
            await db.connect()
            try:
                payment = await db.get_payment("old-charge")
                self.assertIsNotNone(payment)
                self.assertIsNone(payment["refunded_at"])
                await db.mark_payment_refunded("old-charge", now=555)
                self.assertEqual((await db.get_payment("old-charge"))["refunded_at"], 555)
            finally:
                await db.close()


    async def test_60_one_time_voice_is_forwarded_without_probe_delete(self):
        from types import SimpleNamespace
        original = media_message(600, "voice", caption="Голос").model_copy(
            update={"has_protected_content": True}
        )
        self.bot.send_voice.return_value = SimpleNamespace(message_id=990)
        reply = make_message(
            601, sender_id=OWNER_ID, first_name="Владелец",
            text="Сохрани голосовое", reply_to=original,
        )
        await self.service.handle_business_message(reply)
        self.bot.send_voice.assert_awaited_once()
        kwargs = self.bot.send_voice.await_args.kwargs
        self.assertEqual(kwargs["chat_id"], OWNER_ID)
        self.assertEqual(kwargs["voice"], "voice_1")
        self.assertIn("Иван Петров", kwargs["caption"])
        self.bot.delete_message.assert_not_awaited()
        row = await self.db.get_message(CHAT_ID, 600)
        self.assertIsNotNone(row)
        self.assertEqual(row["msg_type"], "voice")
        self.assertEqual(row["file_id"], "voice_1")

        # Even without the flag, a voice that never arrived as a separate
        # business_message (self-destructing) is forwarded, not probe-deleted.
        self.bot.send_voice.reset_mock()
        self.bot.delete_message.reset_mock()
        self.bot.send_voice.return_value = SimpleNamespace(message_id=991)
        original2 = media_message(602, "voice", caption="")
        reply2 = make_message(
            603, sender_id=OWNER_ID, first_name="Владелец", text=".", reply_to=original2,
        )
        await self.service.handle_business_message(reply2)
        self.bot.send_voice.assert_awaited_once()
        self.assertEqual(self.bot.send_voice.await_args.kwargs["voice"], "voice_1")
        self.bot.delete_message.assert_not_awaited()

    async def test_61_stars_balance_command(self):
        from datetime import datetime, timezone
        from types import SimpleNamespace
        self.bot.get_my_star_balance.return_value = SimpleNamespace(amount=687)
        self.bot.get_star_transactions.return_value = SimpleNamespace(transactions=[
            SimpleNamespace(amount=69, date=datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)),
            SimpleNamespace(amount=-69, date=datetime(2026, 12, 21, 13, 0, tzinfo=timezone.utc)),
        ])
        await self.service.handle_stars_command(make_message(
            700, sender_id=OWNER_ID, first_name="Владелец", chat_id=OWNER_ID, text="/stars",
        ))
        self.assertEqual(self.bot.send_message.await_count, 1)
        text = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("687", text)
        self.assertIn("+69", text)
        self.assertIn("-69", text)
        self.assertIn("баланс владельца бота", text)

        self.bot.send_message.reset_mock()
        await self.service.handle_stars_command(make_message(
            701, sender_id=INTERLOCUTOR_ID, text="/stars",
        ))
        self.bot.send_message.assert_not_awaited()

    async def test_62_new_user_trial_once_and_owner_excluded(self):
        now = int(time.time())
        # Owner /start never gets a trial subscription row.
        await self.service.handle_start(make_message(
            800, sender_id=OWNER_ID, first_name="Владелец",
            text="/start", chat_id=OWNER_ID,
        ))
        self.assertIsNone(await self.db.get_subscription(OWNER_ID))
        self.assertNotIn("Вам активирован бесплатный доступ", self.sent_texts()[-1])
        self.bot.send_message.reset_mock()

        # Brand-new user gets exactly 7 days once.
        await self.service.handle_start(make_message(
            801, sender_id=401, first_name="Новичок", text="/start", chat_id=401,
        ))
        sub = await self.db.get_subscription(401)
        self.assertIsNotNone(sub)
        self.assertEqual(sub["lifetime"], 0)
        self.assertGreaterEqual(sub["paid_until"], now + 7 * 86400)
        self.assertLessEqual(sub["paid_until"], int(time.time()) + 7 * 86400)
        first_until = sub["paid_until"]
        text = self.sent_texts()[-1]
        self.assertIn("Вам активирован бесплатный доступ на <b>7 дней</b>", text)
        self.assertIn("Подписка активна до", text)
        # Not the owner: the admin panel button stays hidden.
        rows = self.bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertNotIn(
            "adm:menu", [btn.callback_data for row in rows for btn in row]
        )
        self.bot.send_message.reset_mock()

        # Second /start does not extend or re-grant the trial.
        await self.service.handle_start(make_message(
            802, sender_id=401, first_name="Новичок", text="/start", chat_id=401,
        ))
        self.assertEqual((await self.db.get_subscription(401))["paid_until"], first_until)
        self.assertNotIn("Вам активирован бесплатный доступ", self.sent_texts()[-1])
        self.bot.send_message.reset_mock()

        # A user already present in `users` but without a subscription
        # (e.g. a legacy DB row) is not treated as new and gets no trial.
        self.assertTrue(await self.db.register_user(402, now=now - 1000))
        await self.service.handle_start(make_message(
            803, sender_id=402, first_name="Старый", text="/start", chat_id=402,
        ))
        self.assertIsNone(await self.db.get_subscription(402))
        self.assertIn("Подписка не активна", self.sent_texts()[-1])
        self.assertNotIn("Вам активирован бесплатный доступ", self.sent_texts()[-1])
        self.bot.send_message.reset_mock()

        # After an admin reset removes the users row, the same ID can be
        # tested again as a new user and gets the trial once more.
        await self.db.admin_delete_user(401, "reset")
        await self.service.handle_start(make_message(
            804, sender_id=401, first_name="Новичок", text="/start", chat_id=401,
        ))
        sub = await self.db.get_subscription(401)
        self.assertIsNotNone(sub)
        self.assertGreaterEqual(sub["paid_until"], now + 7 * 86400)
        self.assertLessEqual(sub["paid_until"], int(time.time()) + 7 * 86400)
        self.assertIn(
            "Вам активирован бесплатный доступ на <b>7 дней</b>",
            self.sent_texts()[-1],
        )

    async def test_63_owner_chats_and_messages_viewer(self):
        from types import SimpleNamespace

        def make_callback(data, user_id=OWNER_ID):
            return SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=user_id),
                message=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=90),
                answer=AsyncMock(),
            )

        await self.db.save_connection(SimpleNamespace(
            id=CONN_ID, user=SimpleNamespace(id=OWNER_ID),
            user_chat_id=OWNER_ID, is_enabled=True,
        ))
        await self.db.save_connection(SimpleNamespace(
            id="conn-old", user=SimpleNamespace(id=OWNER_ID),
            user_chat_id=OWNER_ID, is_enabled=False,
        ))
        await self.db.save_connection(SimpleNamespace(
            id="other-conn", user=SimpleNamespace(id=333),
            user_chat_id=333, is_enabled=True,
        ))

        async def put(chat_id, message_id, *, text, sender_id=INTERLOCUTOR_ID,
                      sender_name="Иван Петров", conn=CONN_ID, timestamp=None,
                      msg_type="text", is_owner=False):
            await self.db.upsert_message(app.ParsedMessage(
                chat_id=chat_id, message_id=message_id, sender_id=sender_id,
                sender_name=sender_name, msg_type=msg_type, text=text,
                file_id=None, business_connection_id=conn, is_owner=is_owner,
                reply_to_message_id=None,
                timestamp=timestamp if timestamp is not None else 1_700_000_000 + message_id,
            ))

        base = 1_700_000_000
        # Chat 222: 7 messages across two owner connections (newest id 7).
        for mid in range(1, 8):
            owner_msg = mid == 7
            await put(
                CHAT_ID, mid,
                text=f"Сообщение {mid}",
                sender_id=OWNER_ID if owner_msg else INTERLOCUTOR_ID,
                sender_name="Владелец" if owner_msg else "Иван Петров",
                conn="conn-old" if mid == 6 else CONN_ID,
                timestamp=base + mid,
                is_owner=owner_msg,
            )
        # Six more chats 223..228, one message each: 7 chats total.
        for index, chat_id in enumerate(range(223, 229), start=1):
            await put(
                chat_id, 100 + index,
                text=f"Чат {chat_id}",
                sender_name=f"Друг {index}",
                timestamp=base + 100 + index,
            )
        # Another owner's chat with the same chat_id must never leak.
        await put(
            CHAT_ID, 900, text="Чужое сообщение", sender_id=333,
            sender_name="Другой", conn="other-conn", timestamp=base + 999,
        )

        chats = await self.db.get_owner_chats(OWNER_ID)
        self.assertEqual(len(chats), 7)
        self.assertEqual(int(chats[0]["chat_id"]), 228)  # newest last_at first
        by_id = {int(c["chat_id"]): c for c in chats}
        self.assertEqual(by_id[CHAT_ID]["message_count"], 7)  # other owner excluded
        self.assertEqual(by_id[CHAT_ID]["peer_name"], "Иван Петров")
        self.assertEqual(by_id[223]["message_count"], 1)

        other_chats = await self.db.get_owner_chats(333)
        self.assertEqual([int(c["chat_id"]) for c in other_chats], [CHAT_ID])
        self.assertEqual(other_chats[0]["message_count"], 1)

        page_rows, total = await self.db.get_owner_chat_messages_page(
            OWNER_ID, CHAT_ID, limit=5, offset=0,
        )
        self.assertEqual(total, 7)
        self.assertEqual([r["message_id"] for r in page_rows], [7, 6, 5, 4, 3])
        older_rows, _ = await self.db.get_owner_chat_messages_page(
            OWNER_ID, CHAT_ID, limit=5, offset=5,
        )
        self.assertEqual([r["message_id"] for r in older_rows], [2, 1])
        # Another owner sees only their own message in this chat, and gets
        # nothing for a chat that belongs to the primary owner only.
        foreign_rows, foreign_total = await self.db.get_owner_chat_messages_page(
            333, CHAT_ID, limit=5, offset=0,
        )
        self.assertEqual(
            ([r["message_id"] for r in foreign_rows], foreign_total), ([900], 1)
        )
        self.assertEqual(
            await self.db.get_owner_chat_messages_page(333, 223, limit=5, offset=0),
            ([], 0),
        )

        # Parser edge cases.
        self.assertEqual(app.parse_owner_chats_page("profile:chats"), 0)
        self.assertEqual(app.parse_owner_chats_page("profile:chats:2"), 2)
        for bad in [None, "profile:chats:-1", "profile:chats:x",
                    "profile:chats:1:2", "profile:chat:1:0"]:
            self.assertIsNone(app.parse_owner_chats_page(bad))
        self.assertEqual(app.parse_owner_chat_payload("profile:chat:222:1"), (222, 1))
        self.assertEqual(app.parse_owner_chat_payload("profile:chat:-100:0"), (-100, 0))
        for bad in [None, "profile:chat:222", "profile:chat:x:0",
                    "profile:chat:222:-1", "profile:chat:222:0:1"]:
            self.assertIsNone(app.parse_owner_chat_payload(bad))

        # Page 1 of the chat list (6 per page): newest chats + "next" button.
        cb = make_callback("profile:chats")
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Сохранённые переписки", edit["text"])
        self.assertIn("Всего чатов: <b>7</b>", edit["text"])
        self.assertIn("страница 1/2", edit["text"])
        kb = edit["reply_markup"].inline_keyboard
        callbacks = [btn.callback_data for row in kb for btn in row]
        self.assertEqual(
            callbacks,
            [f"profile:chat:{c}:0" for c in (228, 227, 226, 225, 224, 223)]
            + ["profile:chats:1", "profile:menu"],
        )
        self.assertNotIn(f"profile:chat:{CHAT_ID}:0", callbacks)

        # Page 2 holds the remaining chat; a huge page number is clamped.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("profile:chats:99")
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("страница 2/2", edit["text"])
        kb = edit["reply_markup"].inline_keyboard
        self.assertEqual(
            [[btn.callback_data for btn in row] for row in kb],
            [[f"profile:chat:{CHAT_ID}:0"], ["profile:chats:0"], ["profile:menu"]],
        )

        # Chat messages: newest first, 5 per page, with older-page navigation.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback(f"profile:chat:{CHAT_ID}:0")
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("<b>Иван Петров</b>", edit["text"])
        self.assertIn(
            f"<code>{CHAT_ID}</code> · всего сообщений: <b>7</b> · страница 1/2",
            edit["text"],
        )
        self.assertIn("1. <b>Вы</b>", edit["text"])
        self.assertIn("Сообщение 7", edit["text"])
        self.assertIn("Сообщение 3", edit["text"])
        self.assertNotIn("Сообщение 2", edit["text"])
        self.assertEqual(
            [[btn.callback_data for btn in row]
             for row in edit["reply_markup"].inline_keyboard],
            [[f"profile:chat:{CHAT_ID}:1"], ["profile:chats:0"]],
        )

        self.bot.edit_message_text.reset_mock()
        cb = make_callback(f"profile:chat:{CHAT_ID}:1")
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("страница 2/2", edit["text"])
        self.assertIn("6. <b>Иван Петров</b>", edit["text"])
        self.assertIn("Сообщение 2", edit["text"])
        self.assertIn("Сообщение 1", edit["text"])
        self.assertNotIn("Сообщение 3", edit["text"])
        self.assertEqual(
            [[btn.callback_data for btn in row]
             for row in edit["reply_markup"].inline_keyboard],
            [[f"profile:chat:{CHAT_ID}:0"], ["profile:chats:0"]],
        )

        # Forged button for someone else's chat: only own data or empty page.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("profile:chat:223:0", user_id=333)
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn(
            "всего сообщений: <b>0</b> · страница 1/1", edit["text"]
        )
        self.assertIn("В этом чате пока нет сохранённых сообщений.", edit["text"])
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("profile:chats", user_id=333)
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Всего чатов: <b>1</b>", edit["text"])
        self.assertIn("Другой", edit["text"])
        self.bot.edit_message_text.reset_mock()
        cb = make_callback(f"profile:chat:{CHAT_ID}:0", user_id=333)
        await self.service.handle_menu_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("всего сообщений: <b>1</b> · страница 1/1", edit["text"])
        self.assertIn("Чужое сообщение", edit["text"])
        self.assertNotIn("Сообщение 7", edit["text"])

    async def test_64_admin_panel_and_delete_by_id(self):
        from types import SimpleNamespace

        self.assertIn("Админ-панель", app.format_admin_panel())
        self.assertIn("Удалить из БД по ID", app.format_admin_panel())
        panel_kb = app.build_admin_panel_keyboard().inline_keyboard
        self.assertEqual(
            [[btn.callback_data for btn in row] for row in panel_kb],
            [
                ["adm:stats", "adm:users"],
                ["adm:search", "adm:payments"],
                ["adm:grant"],
                ["adm:days"],
                ["adm:delete"],
                ["adm:backup"],
                ["menu:main"],
            ],
        )
        self.assertEqual(
            app.parse_admin_delete_payload("adm:del_exe:reset:333"), ("reset", 333)
        )
        self.assertEqual(
            app.parse_admin_delete_payload("adm:del_exe:messages:333"), ("messages", 333)
        )
        self.assertEqual(
            app.parse_admin_delete_payload("adm:del_exe:all:333"), ("all", 333)
        )
        for bad in [
            None, "adm:del_exe:reset", "adm:del_exe:other:333",
            "adm:del_exe:reset:abc", "adm:del_exe:reset:0",
            "adm:plan:333:reset",
        ]:
            self.assertIsNone(app.parse_admin_delete_payload(bad))
        self.assertEqual(list(app.ADMIN_DELETE_MODE_TITLES), ["reset", "messages", "all"])

        await self.db.save_connection(SimpleNamespace(
            id="conn-333", user=SimpleNamespace(id=333),
            user_chat_id=333, is_enabled=True,
        ))
        await self.db.save_connection(SimpleNamespace(
            id="conn-444", user=SimpleNamespace(id=444),
            user_chat_id=444, is_enabled=True,
        ))

        async def seed_333():
            await self.db.save_connection(SimpleNamespace(
                id="conn-333", user=SimpleNamespace(id=333),
                user_chat_id=333, is_enabled=True,
            ))
            await self.db.register_user(333, referrer_id=444, now=4_000_000_000)
            await self.db.register_user(555, referrer_id=333, now=4_000_000_000)
            await self.db.add_subscription_payment(
                user_id=333, plan_id="1m", stars=69, days=30,
                charge_id="charge-333", now=4_000_000_000,
            )
            await self.db.create_promo_code(
                code="TEST7", days=7, max_uses=5, now=4_000_000_000,
            )
            status, *_ = await self.db.redeem_promo_code(
                "TEST7", 333, now=4_000_000_000,
            )
            self.assertEqual(status, "ok")
            await self.db.upsert_message(app.ParsedMessage(
                chat_id=333, message_id=1, sender_id=333, sender_name="Тест",
                msg_type="text", text="тестовое сообщение", file_id=None,
                business_connection_id="conn-333", is_owner=False,
                reply_to_message_id=None, timestamp=4_000_000_000,
            ))
            # Another owner's message must never be deleted by 333's cleanup.
            await self.db.upsert_message(app.ParsedMessage(
                chat_id=444, message_id=2, sender_id=444, sender_name="Друг",
                msg_type="text", text="чужое", file_id=None,
                business_connection_id="conn-444", is_owner=False,
                reply_to_message_id=None, timestamp=4_000_000_000,
            ))

        await seed_333()
        info = await self.db.get_user_admin_info(333)
        self.assertEqual(info["user"]["user_id"], 333)
        self.assertEqual(info["user"]["referrer_id"], 444)
        self.assertEqual(info["referrals_count"], 1)
        self.assertEqual(info["subscription"]["user_id"], 333)
        self.assertEqual(info["payments_count"], 1)
        self.assertEqual(info["payments_stars"], 69)
        self.assertEqual(info["promo_redemptions"], 1)
        self.assertEqual(info["connections_count"], 1)
        self.assertEqual(info["messages_count"], 1)

        # reset: only profile/subscription/payments/promos.
        counts = await self.db.admin_delete_user(333, "reset")
        self.assertEqual(counts, {
            "users": 1, "subscriptions": 1, "payments": 1,
            "promo_redemptions": 1, "messages": 0, "connections": 0,
        })
        info = await self.db.get_user_admin_info(333)
        self.assertIsNone(info["user"])
        self.assertIsNone(info["subscription"])
        self.assertIsNone(await self.db.get_payment("charge-333"))
        self.assertIsNotNone(await self.db.get_message(333, 1))
        self.assertIsNotNone(await self.db.get_connection("conn-333"))
        cursor = await self.db.conn.execute(
            "SELECT uses FROM promo_codes WHERE code = ?", ("TEST7",)
        )
        promo_row = await cursor.fetchone()
        await cursor.close()
        self.assertEqual(promo_row["uses"], 0)
        self.assertIsNotNone(await self.db.get_message(444, 2))

        # messages: only this user's saved messages, profile stays intact.
        await seed_333()
        self.bot.send_message.reset_mock()
        await self.service.handle_start(make_message(
            809, sender_id=333, first_name="Тест", text="/start ref_444", chat_id=333,
        ))
        counts = await self.db.admin_delete_user(333, "messages")
        self.assertEqual(counts["messages"], 1)
        self.assertEqual(counts["users"], 0)
        self.assertEqual(counts["connections"], 0)
        self.assertIsNone(await self.db.get_message(333, 1))
        self.assertIsNotNone((await self.db.get_user_admin_info(333))["user"])
        self.assertIsNotNone(await self.db.get_subscription(333))
        self.assertIsNotNone(await self.db.get_connection("conn-333"))
        self.assertIsNotNone(await self.db.get_message(444, 2))

        # all: profile, subscription, payments, promos, connection, messages.
        await self.db.upsert_message(app.ParsedMessage(
            chat_id=333, message_id=1, sender_id=333, sender_name="Тест",
            msg_type="text", text="тестовое сообщение", file_id=None,
            business_connection_id="conn-333", is_owner=False,
            reply_to_message_id=None, timestamp=4_000_000_000,
        ))
        counts = await self.db.admin_delete_user(333, "all")
        self.assertEqual(counts, {
            "users": 1, "subscriptions": 1, "payments": 1,
            "promo_redemptions": 1, "messages": 1, "connections": 1,
        })
        info = await self.db.get_user_admin_info(333)
        self.assertIsNone(info["user"])
        self.assertIsNone(await self.db.get_subscription(333))
        self.assertIsNone(await self.db.get_message(333, 1))
        self.assertIsNone(await self.db.get_connection("conn-333"))
        self.assertIsNotNone(await self.db.get_message(444, 2))
        with self.assertRaises(ValueError):
            await self.db.admin_delete_user(333, "unknown")

        # After a profile reset the user counts as new again and gets the trial.
        await seed_333()
        self.assertEqual((await self.db.admin_delete_user(333, "reset"))["users"], 1)
        self.bot.send_message.reset_mock()
        await self.service.handle_start(make_message(
            810, sender_id=333, first_name="Тест", text="/start ref_444", chat_id=333,
        ))
        self.assertIn(
            "Вам активирован бесплатный доступ на <b>7 дней</b>",
            self.sent_texts()[-1],
        )

        def make_callback(data, user_id=OWNER_ID):
            return SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=user_id),
                message=SimpleNamespace(chat=SimpleNamespace(id=user_id), message_id=95),
                answer=AsyncMock(),
            )

        # Non-admin cannot open the panel or execute deletions.
        cb = make_callback("adm:menu", user_id=333)
        await self.service.handle_admin_callback(cb)
        self.assertTrue(cb.answer.await_args.kwargs["show_alert"])
        self.bot.edit_message_text.assert_not_awaited()

        cb = make_callback("adm:menu")
        await self.service.handle_admin_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Админ-панель", edit["text"])
        self.assertEqual(
            [[btn.callback_data for btn in row]
             for row in edit["reply_markup"].inline_keyboard],
            [
                ["adm:stats", "adm:users"],
                ["adm:search", "adm:payments"],
                ["adm:grant"],
                ["adm:days"],
                ["adm:delete"],
                ["adm:backup"],
                ["menu:main"],
            ],
        )

        # "Delete by ID" asks for a numeric ID; invalid input keeps waiting.
        self.bot.edit_message_text.reset_mock()
        self.bot.send_message.reset_mock()
        cb = make_callback("adm:delete")
        await self.service.handle_admin_callback(cb)
        self.assertEqual(self.service._awaiting_delete_for, OWNER_ID)
        self.assertIn(
            "Удаление из БД по ID", self.bot.edit_message_text.await_args.kwargs["text"]
        )
        await self.service.handle_admin_grant_user_id(make_message(
            820, sender_id=OWNER_ID, first_name="Владелец",
            text="abc", chat_id=OWNER_ID,
        ))
        self.assertIn("Некорректный ID", self.sent_texts()[-1])
        self.assertEqual(self.service._awaiting_delete_for, OWNER_ID)
        self.bot.send_message.reset_mock()

        # /cancel leaves the awaiting-delete state.
        await self.service.handle_cancel_command(make_message(
            821, sender_id=OWNER_ID, first_name="Владелец",
            text="/cancel", chat_id=OWNER_ID,
        ))
        self.assertIsNone(self.service._awaiting_delete_for)
        self.assertIn("Удаление из БД отменено", self.sent_texts()[-1])
        self.bot.send_message.reset_mock()

        # Entering an ID shows an info card with all three delete actions.
        cb = make_callback("adm:delete")
        await self.service.handle_admin_callback(cb)
        self.bot.send_message.reset_mock()
        await self.service.handle_admin_grant_user_id(make_message(
            822, sender_id=OWNER_ID, first_name="Владелец",
            text=" 333 ", chat_id=OWNER_ID,
        ))
        self.assertIsNone(self.service._awaiting_delete_for)
        card = self.bot.send_message.await_args.kwargs
        self.assertEqual(card["chat_id"], OWNER_ID)
        self.assertIn("ID: <code>333</code>", card["text"])
        self.assertIn("Запись в users: <b>есть</b>", card["text"])
        self.assertIn("Пришёл по ссылке: <code>444</code>", card["text"])
        self.assertIn("Подключений: 1", card["text"])
        self.assertIn("Сообщений: 1", card["text"])
        self.assertEqual(
            [[btn.callback_data for btn in row]
             for row in card["reply_markup"].inline_keyboard],
            [
                ["adm:del_exe:reset:333"],
                ["adm:del_exe:messages:333"],
                ["adm:del_exe:all:333"],
                ["adm:menu"],
            ],
        )

        # Execute "messages" deletion via button.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("adm:del_exe:messages:333")
        await self.service.handle_admin_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Удаление выполнено", edit["text"])
        self.assertIn("Режим: <b>удаление переписок</b>", edit["text"])
        self.assertIn("Переписки: удалено сообщений 1", edit["text"])
        self.assertNotIn("Подписка:", edit["text"])
        self.assertEqual(
            [[btn.callback_data for btn in row]
             for row in edit["reply_markup"].inline_keyboard],
            [["adm:delete"], ["adm:menu", "menu:main"]],
        )
        self.assertIsNone(await self.db.get_message(333, 1))
        self.assertIsNotNone(await self.db.get_subscription(333))
        self.assertIsNotNone(await self.db.get_connection("conn-333"))
        self.assertIsNotNone(await self.db.get_message(444, 2))

        # "all" through the callback removes profile, connections and messages.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("adm:del_exe:all:333")
        await self.service.handle_admin_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Режим: <b>полное удаление по ID</b>", edit["text"])
        self.assertIn("Запись users: удалена", edit["text"])
        self.assertIn("Подключения: удалено записей 1", edit["text"])
        info = await self.db.get_user_admin_info(333)
        self.assertIsNone(info["user"])
        self.assertIsNone(await self.db.get_connection("conn-333"))
        self.assertIsNone(await self.db.get_subscription(333))
        self.assertIsNotNone(await self.db.get_message(444, 2))

        # Stale/malformed delete callback only shows an alert.
        self.bot.edit_message_text.reset_mock()
        cb = make_callback("adm:del_exe:bad:333")
        await self.service.handle_admin_callback(cb)
        self.assertTrue(cb.answer.await_args.kwargs["show_alert"])
        self.bot.edit_message_text.assert_not_awaited()

        # adm:cancel resets the delete/grant input state too.
        self.service._awaiting_delete_for = OWNER_ID
        cb = make_callback("adm:cancel")
        await self.service.handle_admin_callback(cb)
        self.assertIsNone(self.service._awaiting_delete_for)
        self.assertIn(
            "Выдача подписки отменена",
            self.bot.edit_message_text.await_args.kwargs["text"],
        )


class HealthServerTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_health_server_get_root(self):
        # pick a free port
        import socket
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        runner = await app.start_health_server(port, host="127.0.0.1")
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://127.0.0.1:{port}/") as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(await resp.text(), "OK")
                async with session.get(f"http://127.0.0.1:{port}/health") as resp:
                    self.assertEqual(resp.status, 200)
                async with session.get(f"http://127.0.0.1:{port}/missing") as resp:
                    self.assertEqual(resp.status, 404)
        finally:
            await runner.cleanup()

    async def test_self_ping_url_resolution(self):
        old = {k: os.environ.get(k) for k in ["SELF_PING_URL", "RENDER_EXTERNAL_URL"]}
        try:
            for k in old:
                os.environ.pop(k, None)
            self.assertIsNone(app.resolve_self_ping_url())
            os.environ["RENDER_EXTERNAL_URL"] = "https://example.onrender.com/"
            self.assertEqual(app.resolve_self_ping_url(), "https://example.onrender.com/health")
            os.environ["SELF_PING_URL"] = "https://custom.example/ping"
            self.assertEqual(app.resolve_self_ping_url(), "https://custom.example/ping")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    async def test_self_ping_loop_hits_endpoint(self):
        import socket
        hits = []

        async def handler(request):
            hits.append(request.path)
            return aiohttp.web.Response(text="OK")

        web_app = aiohttp.web.Application()
        web_app.router.add_get("/health", handler)
        web_runner = aiohttp.web.AppRunner(web_app)
        await web_runner.setup()
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        site = aiohttp.web.TCPSite(web_runner, host="127.0.0.1", port=port)
        await site.start()
        task = asyncio.create_task(
            app.self_ping_loop(f"http://127.0.0.1:{port}/health", interval=0.05)
        )
        try:
            await asyncio.sleep(0.3)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            await web_runner.cleanup()
        self.assertGreaterEqual(len(hits), 2)
        self.assertEqual(set(hits), {"/health"})

    async def test_settings_defaults_and_validation(self):
        from unittest.mock import patch
        keys = ["BOT_TOKEN", "OWNER_ID", "PORT", "DB_PATH", "TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN"]
        old = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)
            with patch.object(app, "load_dotenv"):
                with self.assertRaises(ValueError):
                    app.load_settings()
                os.environ["BOT_TOKEN"] = "123:abc"
                with self.assertRaises(ValueError):
                    app.load_settings()
                os.environ["OWNER_ID"] = "111"
                s = app.load_settings()
                self.assertEqual(s.port, 8080)
                self.assertEqual(s.db_path, "messages.db")
                self.assertEqual(s.turso_database_url, "")
                self.assertEqual(s.turso_auth_token, "")
                os.environ["PORT"] = "9000"
                os.environ["DB_PATH"] = "custom.db"
                s = app.load_settings()
                self.assertEqual(s.port, 9000)
                self.assertEqual(s.db_path, "custom.db")

                # Turso vars must be provided together and libsql:// is normalized.
                os.environ["TURSO_DATABASE_URL"] = "libsql://dialog-safe.turso.io"
                with self.assertRaises(ValueError):
                    app.load_settings()
                os.environ["TURSO_AUTH_TOKEN"] = "secret-token"
                s = app.load_settings()
                self.assertEqual(s.turso_database_url, "https://dialog-safe.turso.io")
                self.assertEqual(s.turso_auth_token, "secret-token")
                os.environ["TURSO_DATABASE_URL"] = "turso://other.turso.io/"
                s = app.load_settings()
                self.assertEqual(s.turso_database_url, "https://other.turso.io")
                os.environ["TURSO_DATABASE_URL"] = "ftp://bad"
                with self.assertRaises(ValueError):
                    app.load_settings()
                os.environ["TURSO_DATABASE_URL"] = ""
                with self.assertRaises(ValueError):
                    app.load_settings()
                self.assertEqual(app.normalize_turso_url("libsql://x.turso.io"), "https://x.turso.io")
                self.assertEqual(app.normalize_turso_url("https://x.turso.io/"), "https://x.turso.io")
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    async def test_59_turso_http_database_roundtrip(self):
        import base64
        import socket
        import sqlite3
        from types import SimpleNamespace
        from aiohttp import web

        sqlite_db = sqlite3.connect(":memory:")
        seen_auth = []

        def encode(value):
            if value is None:
                return {"type": "null"}
            if isinstance(value, int):
                return {"type": "integer", "value": str(value)}
            if isinstance(value, float):
                return {"type": "float", "value": value}
            if isinstance(value, bytes):
                return {"type": "blob", "base64": base64.b64encode(value).decode()}
            return {"type": "text", "value": str(value)}

        async def pipeline(request):
            seen_auth.append(request.headers.get("Authorization"))
            payload = await request.json()
            results = []
            for item in payload["requests"]:
                if item["type"] == "close":
                    results.append({"type": "ok", "response": {"type": "close"}})
                    continue
                stmt = item["stmt"]
                args = []
                for arg in stmt.get("args", []):
                    if arg["type"] == "null":
                        args.append(None)
                    elif arg["type"] == "integer":
                        args.append(int(arg["value"]))
                    elif arg["type"] == "float":
                        args.append(float(arg["value"]))
                    elif arg["type"] == "blob":
                        args.append(base64.b64decode(arg["base64"]))
                    else:
                        args.append(arg["value"])
                try:
                    cursor = sqlite_db.execute(stmt["sql"], args)
                    cols = []
                    rows = []
                    if cursor.description:
                        cols = [{"name": col[0], "decltype": ""} for col in cursor.description]
                        rows = [[encode(value) for value in row] for row in cursor.fetchall()]
                    results.append({
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": cols,
                                "rows": rows,
                                "affected_row_count": max(cursor.rowcount, 0),
                            },
                        },
                    })
                except Exception as exc:
                    results.append({"type": "error", "error": {"message": str(exc)}})
            return web.json_response({"results": results})

        web_app = web.Application()
        web_app.router.add_post("/v2/pipeline", pipeline)
        runner = web.AppRunner(web_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        db = app.Database(
            ":memory:",
            turso_url=f"http://127.0.0.1:{port}",
            turso_token="test-turso-token",
        )
        try:
            await db.connect()
            self.assertTrue(db.is_remote)
            self.assertIn("Turso", db.label)

            await db.save_connection(SimpleNamespace(
                id="turso-conn",
                user=SimpleNamespace(id=OWNER_ID),
                user_chat_id=OWNER_ID,
                is_enabled=True,
            ))
            conn_row = await db.get_connection("turso-conn")
            self.assertEqual(conn_row["user_id"], OWNER_ID)

            message = app.ParsedMessage(
                chat_id=CHAT_ID, message_id=501, sender_id=INTERLOCUTOR_ID,
                sender_name="Иван", msg_type="voice", text="голос",
                file_id="voice_file", business_connection_id="turso-conn",
                is_owner=False, reply_to_message_id=None, timestamp=4_000_000_000,
            )
            await db.upsert_message(message)
            row = await db.get_message(CHAT_ID, 501)
            self.assertEqual(row["file_id"], "voice_file")
            self.assertEqual(row["text"], "голос")
            cursor = await db.conn.execute(
                "SELECT chat_id FROM messages WHERE message_id = ?", (501,)
            )
            indexed_row = await cursor.fetchone()
            await cursor.close()
            self.assertEqual(indexed_row[0], CHAT_ID)
            self.assertEqual(indexed_row["chat_id"], CHAT_ID)
            stats = await db.get_owner_stats(OWNER_ID)
            self.assertEqual(stats["saved_media"], 1)
            self.assertEqual(await db.get_owner_connection_ids(OWNER_ID), ["turso-conn"])

            paid_until, credited = await db.add_subscription_payment(
                user_id=555, plan_id="1m", stars=69, days=30,
                charge_id="turso-charge", now=4_000_000_000,
            )
            self.assertTrue(credited)
            self.assertEqual(paid_until, 4_000_000_000 + 30 * 86400)
            _, duplicate = await db.add_subscription_payment(
                user_id=555, plan_id="1m", stars=69, days=30,
                charge_id="turso-charge", now=4_000_000_000,
            )
            self.assertFalse(duplicate)
            await db.grant_subscription(user_id=555, plan_id="forever", forever=True)
            self.assertTrue((await db.get_subscription(555))["lifetime"])

            await db.create_promo_code(code="turso7", days=7, max_uses=1, now=4_000_000_000)
            promo = await db.redeem_promo_code("TURSO7", 777, now=4_000_000_000)
            self.assertEqual(promo[0], "ok")
            self.assertEqual((await db.redeem_promo_code("TURSO7", 778))[0], "exhausted")

            self.assertTrue(await db.register_user(888, referrer_id=OWNER_ID, now=4_000_000_000))
            self.assertFalse(await db.register_user(888, now=4_000_000_000))

            claimed = await db.claim_deleted(CHAT_ID, [501], ["turso-conn"])
            self.assertEqual(len(claimed), 1)
            self.assertEqual((await db.get_message(CHAT_ID, 501))["is_deleted"], 1)
            self.assertEqual((await db.get_owner_stats(OWNER_ID))["saved_messages"], 1)

            await db.mark_payment_refunded("turso-charge", now=4_000_000_001)
            self.assertEqual((await db.get_payment("turso-charge"))["refunded_at"], 4_000_000_001)

            with self.assertRaises(RuntimeError):
                await db.conn.execute("SELECT * FROM missing_table")

            # Reconnect: data persists on the (remote) server, not in process memory.
            await db.close()
            await db.connect()
            self.assertEqual((await db.get_subscription(555))["lifetime"], 1)
            self.assertTrue(seen_auth)
            self.assertTrue(all(value == "Bearer test-turso-token" for value in seen_auth))
        finally:
            await db.close()
            await runner.cleanup()
            sqlite_db.close()

    async def test_65_turso_viewer_and_admin_delete_methods(self):
        import base64
        import sqlite3
        from types import SimpleNamespace
        from aiohttp import web

        sqlite_db = sqlite3.connect(":memory:")

        def encode(value):
            if value is None:
                return {"type": "null"}
            if isinstance(value, int):
                return {"type": "integer", "value": str(value)}
            if isinstance(value, float):
                return {"type": "float", "value": value}
            if isinstance(value, bytes):
                return {"type": "blob", "base64": base64.b64encode(value).decode()}
            return {"type": "text", "value": str(value)}

        async def pipeline(request):
            payload = await request.json()
            results = []
            for item in payload["requests"]:
                if item["type"] == "close":
                    results.append({"type": "ok", "response": {"type": "close"}})
                    continue
                stmt = item["stmt"]
                args = []
                for arg in stmt.get("args", []):
                    if arg["type"] == "null":
                        args.append(None)
                    elif arg["type"] == "integer":
                        args.append(int(arg["value"]))
                    elif arg["type"] == "float":
                        args.append(float(arg["value"]))
                    elif arg["type"] == "blob":
                        args.append(base64.b64decode(arg["base64"]))
                    else:
                        args.append(arg["value"])
                try:
                    cursor = sqlite_db.execute(stmt["sql"], args)
                    cols = []
                    rows = []
                    if cursor.description:
                        cols = [{"name": col[0], "decltype": ""} for col in cursor.description]
                        rows = [[encode(value) for value in row] for row in cursor.fetchall()]
                    results.append({
                        "type": "ok",
                        "response": {
                            "type": "execute",
                            "result": {
                                "cols": cols,
                                "rows": rows,
                                "affected_row_count": max(cursor.rowcount, 0),
                            },
                        },
                    })
                except Exception as exc:
                    results.append({"type": "error", "error": {"message": str(exc)}})
            return web.json_response({"results": results})

        web_app = web.Application()
        web_app.router.add_post("/v2/pipeline", pipeline)
        runner = web.AppRunner(web_app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        db = app.Database(
            ":memory:",
            turso_url=f"http://127.0.0.1:{port}",
            turso_token="test-turso-token",
        )
        try:
            await db.connect()
            for conn_id, uid in (
                ("conn-a", OWNER_ID), ("conn-b", OWNER_ID),
                ("conn-c", 333), ("conn-d", 444),
            ):
                await db.save_connection(SimpleNamespace(
                    id=conn_id, user=SimpleNamespace(id=uid),
                    user_chat_id=uid, is_enabled=True,
                ))

            async def put(chat_id, message_id, *, text, conn="conn-a",
                          sender_id=INTERLOCUTOR_ID, sender_name="Иван",
                          timestamp=None, is_owner=False):
                await db.upsert_message(app.ParsedMessage(
                    chat_id=chat_id, message_id=message_id, sender_id=sender_id,
                    sender_name=sender_name, msg_type="text", text=text,
                    file_id=None, business_connection_id=conn,
                    is_owner=is_owner, reply_to_message_id=None,
                    timestamp=timestamp if timestamp is not None else 4_000_000_000 + message_id,
                ))

            for mid in range(1, 7):
                await put(CHAT_ID, mid, text=f"Сообщение {mid}", conn="conn-a")
            # Second owner connection in a different chat.
            await put(223, 7, text="Второй чат", conn="conn-b", timestamp=4_000_000_007)
            # Another owner's message in the same chat must stay isolated.
            await put(
                CHAT_ID, 900, text="Чужое сообщение", conn="conn-c",
                sender_id=333, sender_name="Другой", timestamp=4_000_000_900,
            )
            # Innocent other owner's message that deletions must never touch.
            await put(444, 2, text="Чужое", conn="conn-d",
                      sender_id=444, sender_name="Друг", timestamp=4_000_000_002)

            chats = await db.get_owner_chats(OWNER_ID)
            self.assertEqual([int(c["chat_id"]) for c in chats], [223, CHAT_ID])
            by_id = {int(c["chat_id"]): c for c in chats}
            self.assertEqual(by_id[CHAT_ID]["message_count"], 6)
            self.assertEqual(by_id[CHAT_ID]["peer_name"], "Иван")
            self.assertEqual(by_id[223]["message_count"], 1)
            other_chats = await db.get_owner_chats(333)
            self.assertEqual([int(c["chat_id"]) for c in other_chats], [CHAT_ID])
            self.assertEqual(other_chats[0]["message_count"], 1)
            self.assertEqual(other_chats[0]["peer_name"], "Другой")

            rows, total = await db.get_owner_chat_messages_page(
                OWNER_ID, CHAT_ID, limit=5, offset=0,
            )
            self.assertEqual(total, 6)
            self.assertEqual([r["message_id"] for r in rows], [6, 5, 4, 3, 2])
            rows, total = await db.get_owner_chat_messages_page(
                OWNER_ID, CHAT_ID, limit=5, offset=5,
            )
            self.assertEqual(total, 6)
            self.assertEqual([r["message_id"] for r in rows], [1])
            self.assertEqual(
                await db.get_owner_chat_messages_page(333, 223, limit=5, offset=0),
                ([], 0),
            )

            await db.register_user(333, referrer_id=444, now=4_000_000_000)
            await db.register_user(555, referrer_id=333, now=4_000_000_000)
            await db.add_subscription_payment(
                user_id=333, plan_id="1m", stars=69, days=30,
                charge_id="charge-turso", now=4_000_000_000,
            )
            await db.create_promo_code(
                code="TURSO7", days=7, max_uses=3, now=4_000_000_000,
            )
            self.assertEqual(
                (await db.redeem_promo_code("TURSO7", 333, now=4_000_000_000))[0],
                "ok",
            )

            info = await db.get_user_admin_info(333)
            self.assertEqual(info["user"]["user_id"], 333)
            self.assertEqual(info["user"]["referrer_id"], 444)
            self.assertEqual(info["referrals_count"], 1)
            self.assertEqual(info["subscription"]["user_id"], 333)
            self.assertEqual(info["payments_count"], 1)
            self.assertEqual(info["payments_stars"], 69)
            self.assertEqual(info["promo_redemptions"], 1)
            self.assertEqual(info["connections_count"], 1)
            self.assertEqual(info["messages_count"], 1)

            counts = await db.admin_delete_user(333, "reset")
            self.assertEqual(counts, {
                "users": 1, "subscriptions": 1, "payments": 1,
                "promo_redemptions": 1, "messages": 0, "connections": 0,
            })
            info = await db.get_user_admin_info(333)
            self.assertIsNone(info["user"])
            self.assertIsNone(info["subscription"])
            self.assertEqual(info["messages_count"], 1)
            self.assertEqual(info["connections_count"], 1)
            self.assertIsNotNone(await db.get_message(CHAT_ID, 900))

            counts = await db.admin_delete_user(333, "messages")
            self.assertEqual(counts["messages"], 1)
            self.assertEqual(counts["connections"], 0)
            info = await db.get_user_admin_info(333)
            self.assertEqual(info["messages_count"], 0)
            self.assertEqual(info["connections_count"], 1)
            self.assertIsNone(await db.get_message(CHAT_ID, 900))
            self.assertIsNotNone(await db.get_message(CHAT_ID, 1))
            self.assertIsNotNone(await db.get_message(444, 2))

            await put(
                CHAT_ID, 901, text="Ещё одно", conn="conn-c",
                sender_id=333, sender_name="Другой", timestamp=4_000_000_901,
            )
            counts = await db.admin_delete_user(333, "all")
            self.assertEqual(counts, {
                "users": 0, "subscriptions": 0, "payments": 0,
                "promo_redemptions": 0, "messages": 1, "connections": 1,
            })
            info = await db.get_user_admin_info(333)
            self.assertIsNone(info["user"])
            self.assertEqual(info["messages_count"], 0)
            self.assertEqual(info["connections_count"], 0)
            self.assertIsNotNone(await db.get_message(CHAT_ID, 1))
            self.assertIsNotNone(await db.get_message(444, 2))
            self.assertIsNotNone(await db.get_connection("conn-d"))
            self.assertEqual(
                [int(c["chat_id"]) for c in await db.get_owner_chats(OWNER_ID)],
                [223, CHAT_ID],
            )
        finally:
            await db.close()
            await runner.cleanup()
            sqlite_db.close()


class NewFeaturesTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from types import SimpleNamespace

        self.db = app.Database(":memory:")
        await self.db.connect()
        self.bot = FakeBot()
        self.bot.get_business_connection.return_value = SimpleNamespace(
            id=CONN_ID,
            user=SimpleNamespace(id=OWNER_ID),
            user_chat_id=OWNER_ID,
            is_enabled=True,
        )
        self.service = app.BusinessLogger(self.bot, self.db, OWNER_ID, bot_username="test_bot")

    async def asyncTearDown(self):
        await self.db.close()

    # ----- new features: backup, admin stats/users/payments, expiry,
    # ----- retention, log channel, alerts

    def _callback(self, data, user_id=None):
        from types import SimpleNamespace
        uid = OWNER_ID if user_id is None else user_id
        return SimpleNamespace(
            data=data,
            from_user=SimpleNamespace(id=uid),
            message=SimpleNamespace(chat=SimpleNamespace(id=uid), message_id=90),
            answer=AsyncMock(),
        )

    async def test_66_backup_command_and_button(self):
        import gzip
        import json

        await self.db.register_user(
            333, now=4_000_000_000, username="buyer", full_name="Buyer Name"
        )
        await self.db.upsert_message(app.ParsedMessage(
            chat_id=333, message_id=1, sender_id=333, sender_name="Buyer",
            msg_type="text", text="secret", file_id=None,
            business_connection_id=CONN_ID, is_owner=False,
            reply_to_message_id=None, timestamp=4_000_000_000,
        ))
        owner_msg = make_message(
            500, sender_id=OWNER_ID, first_name="Владелец",
            chat_id=OWNER_ID, text="/backup",
        )
        await self.service.handle_backup_command(owner_msg)
        self.bot.send_document.assert_awaited_once()
        call = self.bot.send_document.await_args
        self.assertEqual(call.kwargs["chat_id"], OWNER_ID)
        doc = call.kwargs["document"]
        self.assertTrue(doc.filename.startswith("dialog-safe-backup-"))
        self.assertTrue(doc.filename.endswith(".json.gz"))
        raw = gzip.decompress(doc.data).decode("utf-8")
        dump = json.loads(raw)
        self.assertEqual(dump["format"], "dialog-safe-backup-v1")
        self.assertEqual(
            set(dump["tables"]),
            {"users", "business_connections", "messages", "subscriptions",
             "payments", "promo_codes", "promo_redemptions", "profiles"},
        )
        self.assertEqual(dump["tables"]["users"][0]["username"], "buyer")
        self.assertEqual(dump["tables"]["messages"][0]["text"], "secret")
        self.assertIn("Бэкап БД", call.kwargs["caption"])

        # Non-owner cannot request a backup.
        self.bot.send_document.reset_mock()
        await self.service.handle_backup_command(make_message(
            501, sender_id=222, chat_id=222, text="/backup",
        ))
        self.bot.send_document.assert_not_awaited()

        # Admin panel button sends the same dump.
        self.bot.send_document.reset_mock()
        cb = self._callback("adm:backup")
        await self.service.handle_admin_callback(cb)
        cb.answer.assert_awaited()
        self.bot.send_document.assert_awaited_once()

        # Export failure is reported without raising.
        self.bot.send_document.reset_mock()
        self.bot.send_document.side_effect = RuntimeError("too big")
        self.bot.send_message.reset_mock()
        self.assertFalse(await self.service._send_backup(OWNER_ID))
        self.bot.send_document.side_effect = None
        self.assertTrue(any(
            "Не удалось отправить файл бэкапа" in c.kwargs.get("text", "")
            for c in self.bot.send_message.await_args_list
        ))

    async def test_67_admin_stats_users_payments_and_card(self):
        from types import SimpleNamespace

        # New columns are present after connect/migrate.
        cur = await self.db.conn.execute("PRAGMA table_info(users)")
        user_cols = {r["name"] for r in await cur.fetchall()}
        await cur.close()
        self.assertTrue({"username", "full_name"}.issubset(user_cols))
        cur = await self.db.conn.execute("PRAGMA table_info(subscriptions)")
        sub_cols = {r["name"] for r in await cur.fetchall()}
        await cur.close()
        self.assertIn("expiry_notified_for", sub_cols)

        now = 4_000_000_000
        await self.db.register_user(
            333, now=now - 100, username="buyer", full_name="Buyer One"
        )
        await self.db.register_user(
            444, referrer_id=333, now=now - 50, username="lucky", full_name="Lucky"
        )
        await self.db.register_user(555, now=now - 10, username="payer")
        await self.db.register_user(666, now=now - 1)
        await self.db.save_connection(SimpleNamespace(
            id="c1", user=SimpleNamespace(id=333), user_chat_id=333, is_enabled=True,
        ))
        await self.db.save_connection(SimpleNamespace(
            id="c2", user=SimpleNamespace(id=444), user_chat_id=444, is_enabled=False,
        ))
        await self.db.add_subscription_payment(
            user_id=333, plan_id="1m", stars=69, days=30,
            charge_id="charge-1", now=now - 20,
        )
        await self.db.add_subscription_payment(
            user_id=555, plan_id="3m", stars=190, days=90,
            charge_id="charge-2", now=now - 5,
        )
        await self.db.mark_payment_refunded("charge-1", now=now - 1)
        await self.db.grant_subscription(user_id=444, plan_id="forever", forever=True, now=now)
        # 666's timed subscription expires in ~1 hour (within 24 h window).
        await self.db.grant_subscription(user_id=666, plan_id="1d", days=1, now=now - 23 * 3600)

        await self.db.upsert_message(app.ParsedMessage(
            chat_id=333, message_id=1, sender_id=333, sender_name="Buyer",
            msg_type="text", text="hello", file_id=None,
            business_connection_id="c1", is_owner=False,
            reply_to_message_id=None, timestamp=now - 30,
        ))
        await self.db.upsert_message(app.ParsedMessage(
            chat_id=333, message_id=2, sender_id=333, sender_name="Buyer",
            msg_type="photo", text="pic", file_id="photo_1",
            business_connection_id="c1", is_owner=False,
            reply_to_message_id=None, timestamp=now - 20,
        ))
        await self.db.claim_deleted(333, [1], ["c1"])

        stats = await self.db.get_admin_stats(now=now)
        self.assertEqual(stats["users_total"], 4)
        self.assertEqual(stats["referrals_total"], 1)
        self.assertEqual(stats["connections_total"], 2)
        self.assertEqual(stats["connections_enabled"], 1)
        self.assertEqual(stats["messages_total"], 2)
        self.assertEqual(stats["messages_media"], 1)
        self.assertEqual(stats["messages_deleted"], 1)
        self.assertEqual(stats["subs_active"], 4)
        self.assertEqual(stats["subs_lifetime"], 1)
        self.assertEqual(stats["subs_expiring"], 1)
        self.assertEqual(stats["payments_count"], 2)
        self.assertEqual(stats["payments_stars"], 259)
        self.assertEqual(stats["payments_buyers"], 2)
        self.assertEqual(stats["refunds_count"], 1)
        self.assertEqual(stats["refunds_stars"], 69)
        self.assertGreaterEqual(stats["payments_today_count"], 0)
        text = app.format_admin_stats(stats)
        self.assertIn("Статистика бота", text)
        self.assertIn("Всего: <b>4</b>", text)
        self.assertIn("<b>259</b>", text)
        self.assertIn("Истекают в ближайшие 24 ч: 1", text)

        # Users page + keyboard.
        rows, total = await self.db.get_users_page(limit=10, offset=0)
        self.assertEqual(total, 4)
        self.assertEqual([int(r["user_id"]) for r in rows], [666, 555, 444, 333])
        users_text = app.format_admin_users_list(
            rows, total=total, page=0, total_pages=1, owner_id=OWNER_ID
        )
        self.assertIn("@buyer", users_text)
        self.assertIn("Buyer One", users_text)
        kb = app.build_admin_users_keyboard(rows, page=0, total_pages=1)
        self.assertEqual(
            [row[0].callback_data for row in kb.inline_keyboard[:-1]],
            ["adm:user:666", "adm:user:555", "adm:user:444", "adm:user:333"],
        )

        # Payments page.
        pay_rows, pay_total = await self.db.get_payments_page(limit=10, offset=0)
        self.assertEqual(pay_total, 2)
        self.assertEqual([r["charge_id"] for r in pay_rows], ["charge-2", "charge-1"])
        pay_text = app.format_admin_payments_list(
            pay_rows, total=pay_total, page=0, total_pages=1, stats=stats
        )
        self.assertIn("charge-1", pay_text)
        self.assertIn("возвращён", pay_text)
        self.assertIn("190", pay_text)
        self.assertIn("/refund", pay_text)

        # User card.
        info = await self.db.get_user_admin_info(333)
        card = app.format_admin_user_card(333, info, owner_id=OWNER_ID)
        self.assertIn("Карточка пользователя", card)
        self.assertIn("@buyer", card)
        self.assertIn("Buyer One", card)
        self.assertIn("69 ⭐", card)
        card_kb = app.build_admin_user_card_keyboard(333, info)
        callbacks = [b.callback_data for row in card_kb.inline_keyboard for b in row]
        self.assertIn("adm:grant_user:333", callbacks)
        self.assertIn("adm:days_user:333", callbacks)
        self.assertIn("adm:del_exe:reset:333", callbacks)

        # Callback UI branches.
        self.bot.edit_message_text.reset_mock()
        await self.service.handle_admin_callback(self._callback("adm:stats"))
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("Статистика бота", edit["text"])

        self.bot.edit_message_text.reset_mock()
        await self.service.handle_admin_callback(self._callback("adm:users"))
        self.assertIn("Пользователи бота", self.bot.edit_message_text.await_args.kwargs["text"])

        self.bot.edit_message_text.reset_mock()
        await self.service.handle_admin_callback(self._callback("adm:payments"))
        self.assertIn("Платежи Stars", self.bot.edit_message_text.await_args.kwargs["text"])

        self.bot.edit_message_text.reset_mock()
        await self.service.handle_admin_callback(self._callback("adm:user:333"))
        self.assertIn("Карточка пользователя", self.bot.edit_message_text.await_args.kwargs["text"])

        self.bot.edit_message_text.reset_mock()
        await self.service.handle_admin_callback(self._callback("adm:grant_user:333"))
        self.assertIn("Выдача подписки", self.bot.edit_message_text.await_args.kwargs["text"])

        # Non-admin callbacks are rejected.
        self.bot.edit_message_text.reset_mock()
        cb = self._callback("adm:stats", user_id=222)
        await self.service.handle_admin_callback(cb)
        cb.answer.assert_awaited_with("Недоступно.", show_alert=True)
        self.bot.edit_message_text.assert_not_awaited()

        # Parsers.
        self.assertEqual(app.parse_admin_users_page("adm:users"), 0)
        self.assertEqual(app.parse_admin_users_page("adm:users:2"), 2)
        self.assertIsNone(app.parse_admin_users_page("adm:users:abc"))
        self.assertEqual(app.parse_admin_payments_page("adm:payments"), 0)
        self.assertEqual(app.parse_admin_payments_page("adm:payments:3"), 3)
        self.assertEqual(app.parse_admin_user_id("adm:user:333"), 333)
        self.assertIsNone(app.parse_admin_user_id("adm:user:0"))
        self.assertEqual(app.parse_admin_user_action("adm:grant_user:333", "grant_user"), 333)
        self.assertEqual(app.parse_admin_user_action("adm:days_user:333", "days_user"), 333)

    async def test_68_admin_search_and_manual_days(self):
        now = 4_000_000_000
        await self.db.register_user(
            333, now=now - 10, username="ivan", full_name="Ivan Petrov"
        )
        await self.db.register_user(
            444, now=now - 5, username="ivan2", full_name="Ivan Two"
        )
        self.assertEqual([int(r["user_id"]) for r in await self.db.find_users("333")], [333])
        self.assertEqual([int(r["user_id"]) for r in await self.db.find_users("@ivan")], [444, 333])
        self.assertEqual([int(r["user_id"]) for r in await self.db.find_users("Petrov")], [333])
        self.assertEqual(await self.db.find_users("nobody-here"), [])
        self.assertEqual(await self.db.find_users(""), [])

        # Search prompt -> single match opens the user card.
        self.bot.send_message.reset_mock()
        await self.service.handle_admin_callback(self._callback("adm:search"))
        self.assertEqual(self.service._awaiting_search_for, OWNER_ID)
        await self.service.handle_admin_grant_user_id(make_message(
            600, sender_id=OWNER_ID, chat_id=OWNER_ID, text="333",
        ))
        sent = self.bot.send_message.await_args_list
        self.assertTrue(any("Карточка пользователя" in c.kwargs["text"] for c in sent))

        # Multiple matches show a result list with buttons.
        await self.service.handle_admin_callback(self._callback("adm:search"))
        self.bot.send_message.reset_mock()
        await self.service.handle_admin_grant_user_id(make_message(
            603, sender_id=OWNER_ID, chat_id=OWNER_ID, text="Ivan",
        ))
        call = self.bot.send_message.await_args_list[-1]
        self.assertIn("Найдено: <b>2</b>", call.kwargs["text"])
        kb = call.kwargs["reply_markup"].inline_keyboard
        self.assertIn("adm:user:333", [b.callback_data for row in kb for b in row])

        # Manual days: "ID DAYS" extends subscription and notifies the user.
        await self.service.handle_admin_callback(self._callback("adm:days"))
        self.assertEqual(self.service._awaiting_days_for, OWNER_ID)
        self.bot.send_message.reset_mock()
        await self.service.handle_admin_grant_user_id(make_message(
            604, sender_id=OWNER_ID, chat_id=OWNER_ID, text="333 5",
        ))
        sub = await self.db.get_subscription(333)
        self.assertGreater(sub["paid_until"], int(time.time()) + 4 * 86400)
        self.assertEqual(sub["lifetime"], 0)
        sent = self.bot.send_message.await_args_list
        self.assertTrue(any(c.kwargs["chat_id"] == 333 and "Подписка" in c.kwargs["text"] for c in sent))
        self.assertTrue(any(
            "Подписка начислена" in c.kwargs["text"] and "5 дн." in c.kwargs["text"]
            for c in sent
        ))

        # Prefilled target from the user card: only "forever" is needed.
        await self.service.handle_admin_callback(self._callback("adm:days_user:333"))
        self.assertEqual(self.service._awaiting_days_target, 333)
        await self.service.handle_admin_grant_user_id(make_message(
            605, sender_id=OWNER_ID, chat_id=OWNER_ID, text="forever",
        ))
        sub = await self.db.get_subscription(333)
        self.assertEqual(sub["lifetime"], 1)

        # Invalid input keeps/re-asks instead of crashing.
        await self.service.handle_admin_callback(self._callback("adm:days"))
        self.bot.send_message.reset_mock()
        await self.service.handle_admin_grant_user_id(make_message(
            606, sender_id=OWNER_ID, chat_id=OWNER_ID, text="abc 7",
        ))
        self.assertTrue(any(
            "Некорректный ID" in c.kwargs["text"]
            for c in self.bot.send_message.await_args_list
        ))

        # /cancel clears search state.
        await self.service.handle_admin_callback(self._callback("adm:search"))
        await self.service.handle_cancel_command(make_message(
            607, sender_id=OWNER_ID, chat_id=OWNER_ID, text="/cancel",
        ))
        self.assertIsNone(self.service._awaiting_search_for)

    async def test_69_expiry_reminder_once_per_period(self):
        now0 = 4_000_000_000
        paid_333, _ = await self.db.grant_subscription(
            user_id=333, plan_id="trial", days=7, now=now0,
        )
        await self.db.grant_subscription(
            user_id=444, plan_id="forever", forever=True, now=now0,
        )
        await self.db.grant_subscription(
            user_id=555, plan_id="1m", days=30, now=now0,
        )

        # More than 24 h left -> no reminder.
        self.assertEqual(
            await app.notify_expiring_subscriptions(
                self.service, now=paid_333 - 25 * 3600
            ),
            0,
        )
        # 24 h left -> exactly one reminder for 333 (444 is lifetime, 555 still far).
        sent = await app.notify_expiring_subscriptions(
            self.service, now=paid_333 - 23 * 3600
        )
        self.assertEqual(sent, 1)
        calls = self.bot.send_message.await_args_list
        channels = [c.kwargs["chat_id"] for c in calls]
        self.assertEqual(channels, [333])
        self.assertIn("Подписка скоро закончится", calls[0].kwargs["text"])
        sub = await self.db.get_subscription(333)
        self.assertEqual(int(sub["expiry_notified_for"]), int(paid_333))

        # Repeated check in the same period does not notify again.
        self.assertEqual(
            await app.notify_expiring_subscriptions(
                self.service, now=paid_333 - 22 * 3600
            ),
            0,
        )
        # Lifetime user and far-away subscription are never reminded.
        self.assertEqual(
            await app.notify_expiring_subscriptions(
                self.service, now=now0 + 29 * 86400 + 3600
            ),
            1,
        )
        self.assertEqual(
            self.bot.send_message.await_args_list[-1].kwargs["chat_id"], 555
        )
        # Extending 333 gives a new paid_until -> reminder fires again near the new end.
        new_until, credited = await self.db.add_subscription_payment(
            user_id=333, plan_id="1m", stars=69, days=30,
            charge_id="charge-exp", now=paid_333 - 100,
        )
        self.assertTrue(credited)
        self.assertGreater(new_until, paid_333)
        self.assertEqual(
            await app.notify_expiring_subscriptions(
                self.service, now=new_until - 10 * 3600
            ),
            1,
        )
        self.assertEqual(
            self.bot.send_message.await_args_list[-1].kwargs["chat_id"], 333
        )

    async def test_70_message_retention_cleanup(self):
        now0 = 4_000_000_000
        for mid, age_days in ((1, 40), (2, 29), (3, 1)):
            await self.db.upsert_message(app.ParsedMessage(
                chat_id=900, message_id=mid, sender_id=INTERLOCUTOR_ID,
                sender_name="Иван", msg_type="text", text=f"msg {mid}",
                file_id=None, business_connection_id=CONN_ID, is_owner=False,
                reply_to_message_id=None, timestamp=now0 - age_days * 86400,
            ))
        self.assertEqual(await app.run_message_retention_once(self.db, 0, now=now0), 0)
        self.assertEqual(await app.run_message_retention_once(self.db, 30, now=now0), 1)
        self.assertIsNone(await self.db.get_message(900, 1))
        self.assertIsNotNone(await self.db.get_message(900, 2))
        self.assertIsNotNone(await self.db.get_message(900, 3))
        # Ten days later message 2 (now 39 days old) is removed too.
        self.assertEqual(
            await app.run_message_retention_once(self.db, 30, now=now0 + 10 * 86400), 1
        )
        self.assertIsNone(await self.db.get_message(900, 2))
        self.assertIsNotNone(await self.db.get_message(900, 3))

    async def test_71_log_channel_forwarding(self):
        channel_id = -1004352981142
        service = app.BusinessLogger(
            self.bot, self.db, OWNER_ID, bot_username="test_bot",
            log_channel_id=channel_id,
        )
        await service.handle_business_message(make_message(10, text="Привет <мир> & все"))
        self.assertIsNotNone(await self.db.get_message(CHAT_ID, 10))
        call = self.bot.send_message.await_args
        self.assertEqual(call.kwargs["chat_id"], channel_id)
        self.assertIn("Входящее", call.kwargs["text"])
        self.assertIn(f"<code>{CHAT_ID}</code>", call.kwargs["text"])
        self.assertIn("Привет &lt;мир&gt; &amp; все", call.kwargs["text"])
        self.bot.send_message.reset_mock()

        # Owner's outgoing message is posted as "Исходящее".
        await service.handle_business_message(make_message(
            11, sender_id=OWNER_ID, first_name="Владелец", text="Ответ",
        ))
        call = self.bot.send_message.await_args
        self.assertEqual(call.kwargs["chat_id"], channel_id)
        self.assertIn("Исходящее", call.kwargs["text"])
        self.assertIn("Ответ", call.kwargs["text"])
        self.bot.send_message.reset_mock()

        # Media is reposted to the channel with the header as caption.
        await service.handle_business_message(media_message(12, "photo", caption="фото <к>"))
        call = self.bot.send_photo.await_args
        self.assertEqual(call.kwargs["chat_id"], channel_id)
        self.assertEqual(call.kwargs["photo"], "photo_big")
        self.assertIn("Входящее", call.kwargs["caption"])
        self.assertIn("фото &lt;к&gt;", call.kwargs["caption"])
        self.bot.send_photo.reset_mock()

        # Stickers send the header text first, then the sticker itself.
        self.bot.send_message.reset_mock()
        await service.handle_business_message(media_message(13, "sticker"))
        self.assertEqual(self.bot.send_message.await_args.kwargs["chat_id"], channel_id)
        self.assertIn("Входящее", self.bot.send_message.await_args.kwargs["text"])
        self.assertEqual(self.bot.send_sticker.await_args.kwargs["chat_id"], channel_id)

        # A channel failure must not prevent saving the message.
        self.bot.send_message.reset_mock()
        self.bot.send_message.side_effect = RuntimeError("channel unavailable")
        await service.handle_business_message(make_message(14, text="всё равно сохранить"))
        self.bot.send_message.side_effect = None
        self.assertIsNotNone(await self.db.get_message(CHAT_ID, 14))

        # Without log_channel_id nothing is forwarded.
        self.bot.send_message.reset_mock()
        await self.service.handle_business_message(make_message(15, text="тихо"))
        self.bot.send_message.assert_not_awaited()

        header = app.format_channel_message_header(
            app.parse_message(make_message(16, text="x"), OWNER_ID), OWNER_ID
        )
        self.assertIn("Входящее", header)
        self.assertIn("Владелец", header)

    async def test_72_new_settings_and_error_alerts(self):
        from unittest.mock import patch
        keys = [
            "BOT_TOKEN", "OWNER_ID", "PORT", "DB_PATH",
            "TURSO_DATABASE_URL", "TURSO_AUTH_TOKEN",
            "LOG_CHANNEL_ID", "MESSAGE_RETENTION_DAYS",
        ]
        old = {k: os.environ.get(k) for k in keys}
        try:
            for k in keys:
                os.environ.pop(k, None)
            with patch.object(app, "load_dotenv"):
                os.environ["BOT_TOKEN"] = "123:abc"
                os.environ["OWNER_ID"] = "111"
                settings = app.load_settings()
                self.assertIsNone(settings.log_channel_id)
                self.assertEqual(settings.message_retention_days, 30)

                os.environ["LOG_CHANNEL_ID"] = "-1004352981142"
                os.environ["MESSAGE_RETENTION_DAYS"] = "14"
                settings = app.load_settings()
                self.assertEqual(settings.log_channel_id, -1004352981142)
                self.assertEqual(settings.message_retention_days, 14)

                os.environ["MESSAGE_RETENTION_DAYS"] = "0"
                self.assertEqual(app.load_settings().message_retention_days, 0)

                os.environ["LOG_CHANNEL_ID"] = "not-a-number"
                with self.assertRaises(ValueError):
                    app.load_settings()
                os.environ["LOG_CHANNEL_ID"] = "0"
                with self.assertRaises(ValueError):
                    app.load_settings()
                os.environ["LOG_CHANNEL_ID"] = "-1004352981142"
                os.environ["MESSAGE_RETENTION_DAYS"] = "-5"
                with self.assertRaises(ValueError):
                    app.load_settings()
                os.environ["MESSAGE_RETENTION_DAYS"] = "abc"
                with self.assertRaises(ValueError):
                    app.load_settings()
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

        # Unhandled error alerts the owner once per minute.
        from aiogram.types import Update
        from aiogram.exceptions import TelegramConflictError
        try:
            raise RuntimeError("boom <bad>")
        except RuntimeError as exc:
            event = ErrorEvent(
                update=Update(update_id=77, message=make_message(1)), exception=exc
            )
        await self.service.alert_owner("🚀 <b>Бот запущен</b>")
        call = self.bot.send_message.await_args
        self.assertEqual(call.kwargs["chat_id"], OWNER_ID)
        self.assertIn("Бот запущен", call.kwargs["text"])

        self.bot.send_message.reset_mock()
        self.assertTrue(await self.service.handle_error(event))
        call = self.bot.send_message.await_args
        self.assertEqual(call.kwargs["chat_id"], OWNER_ID)
        self.assertIn("Ошибка в боте", call.kwargs["text"])
        self.assertIn("boom &lt;bad&gt;", call.kwargs["text"])
        # Second error within a minute is logged but not sent.
        self.bot.send_message.reset_mock()
        self.assertTrue(await self.service.handle_error(event))
        self.bot.send_message.assert_not_awaited()
        # Polling conflicts during deploys are not alerted at all.
        self.service._last_error_alert_at = 0
        try:
            raise TelegramConflictError(
                method=app.Bot("123:abc").get_updates,
                message="Conflict: terminated by other getUpdates request",
            )
        except TelegramConflictError as exc:
            conflict_event = ErrorEvent(
                update=Update(update_id=78, message=make_message(1)), exception=exc
            )
        self.bot.send_message.reset_mock()
        self.assertTrue(await self.service.handle_error(conflict_event))
        self.bot.send_message.assert_not_awaited()

    async def test_73_profiles_and_channel_header(self):
        from types import SimpleNamespace

        msg = make_message(
            1, text="Привет", username="ivan_nick", chat_username="ivan_nick",
        )
        parsed = app.parse_message(msg, OWNER_ID)
        self.assertEqual(parsed.sender_username, "ivan_nick")
        self.assertEqual(parsed.chat_username, "ivan_nick")
        self.assertEqual(parsed.chat_name, "Иван")

        channel_id = -1004352981142
        service = app.BusinessLogger(
            self.bot, self.db, OWNER_ID, bot_username="test_bot",
            log_channel_id=channel_id,
        )
        await service.handle_business_message(make_message(
            10, text="Входящее", username="ivan_nick", chat_username="ivan_nick",
        ))
        peer = await self.db.get_profile(CHAT_ID)
        self.assertEqual(peer["username"], "ivan_nick")
        self.assertEqual(peer["full_name"], "Иван Петров")
        call = self.bot.send_message.await_args
        header = call.kwargs["text"]
        self.assertIn("📩 <b>Входящее</b>", header)
        self.assertIn("🔌 Владелец:", header)
        self.assertIn("👥 Собеседник: Иван Петров · <code>@ivan_nick</code>", header)
        self.assertIn("✍️ Написал:", header)
        self.assertEqual(call.kwargs["chat_id"], channel_id)
        kb = call.kwargs["reply_markup"].inline_keyboard
        callbacks = [btn.callback_data for row in kb for btn in row]
        self.assertEqual(
            callbacks,
            [f"lc:o:{OWNER_ID}:{CHAT_ID}", "lc:l:0"],
        )
        self.bot.send_message.reset_mock()

        # Outgoing message remembers the owner's profile and shows both users.
        await service.handle_business_message(make_message(
            11, sender_id=OWNER_ID, first_name="Владелец",
            text="Ответ", username="owner_nick", chat_username="ivan_nick",
        ))
        owner = await self.db.get_profile(OWNER_ID)
        self.assertEqual(owner["username"], "owner_nick")
        header = self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("📤 <b>Исходящее</b>", header)
        self.assertIn("Владелец: Владелец · <code>@owner_nick</code>", header)
        self.assertIn("Собеседник: Иван Петров · <code>@ivan_nick</code>", header)

        # Empty values never erase already stored profile fields.
        await self.db.upsert_profile(CHAT_ID, username="", full_name="")
        await self.db.upsert_profile(CHAT_ID, username="new_nick", full_name="")
        peer = await self.db.get_profile(CHAT_ID)
        self.assertEqual(peer["username"], "new_nick")
        self.assertEqual(peer["full_name"], "Иван Петров")

        # /start and business_connection remember profiles too.
        await self.service.handle_start(make_message(
            500, sender_id=444, chat_id=444, first_name="Друг",
            text="/start", username="friend_nick",
        ))
        friend = await self.db.get_profile(444)
        self.assertEqual(friend["username"], "friend_nick")
        await self.service.handle_business_connection(SimpleNamespace(
            id="conn-profile",
            user=SimpleNamespace(
                id=555, username="biz_owner", full_name="Бизнес Владелец"
            ),
            user_chat_id=555, is_enabled=True,
        ))
        owner555 = await self.db.get_profile(555)
        self.assertEqual(owner555["username"], "biz_owner")
        self.assertEqual(owner555["full_name"], "Бизнес Владелец")

        # get_owner_chats prefers profiles and falls back to sender_name.
        await self.db.upsert_message(app.ParsedMessage(
            chat_id=777, message_id=1, sender_id=777, sender_name="Старое Имя",
            msg_type="text", text="x", file_id=None,
            business_connection_id=CONN_ID, is_owner=False,
            reply_to_message_id=None, timestamp=1_700_000_500,
        ))
        chats = await self.db.get_owner_chats(OWNER_ID)
        by_id = {int(c["chat_id"]): c for c in chats}
        self.assertEqual(by_id[CHAT_ID]["peer_name"], "Иван Петров")
        self.assertEqual(by_id[CHAT_ID]["peer_username"], "new_nick")
        self.assertEqual(by_id[777]["peer_name"], "Старое Имя")
        self.assertEqual(by_id[777]["peer_username"], "")
        self.assertEqual(by_id[CHAT_ID]["owner_username"], "owner_nick")

        # Backup now contains the profiles table.
        dump = await self.db.export_backup()
        self.assertIn("profiles", dump["tables"])

    async def test_74_log_chats_list_and_chats_command(self):
        from types import SimpleNamespace

        await self.db.save_connection(SimpleNamespace(
            id="conn-a", user=SimpleNamespace(id=OWNER_ID),
            user_chat_id=OWNER_ID, is_enabled=True,
        ))
        await self.db.save_connection(SimpleNamespace(
            id="conn-b", user=SimpleNamespace(id=333),
            user_chat_id=333, is_enabled=True,
        ))
        await self.db.upsert_profile(
            OWNER_ID, username="owner1", full_name="Первый Владелец"
        )
        await self.db.upsert_profile(
            333, username="owner2", full_name="Второй Владелец"
        )
        await self.db.upsert_profile(
            207, username="peer207", full_name="Пир 207"
        )
        base = 1_700_100_000
        # Chats 201..206 belong to owner 111, chat 207 belongs to owner 333.
        for index, chat_id in enumerate(range(201, 207), start=1):
            await self.db.upsert_message(app.ParsedMessage(
                chat_id=chat_id, message_id=1, sender_id=chat_id,
                sender_name=f"Друг {chat_id}", msg_type="text", text="привет",
                file_id=None, business_connection_id="conn-a", is_owner=False,
                reply_to_message_id=None, timestamp=base + index,
            ))
        await self.db.upsert_message(app.ParsedMessage(
            chat_id=207, message_id=1, sender_id=207,
            sender_name="Друг 207", msg_type="text", text="привет",
            file_id=None, business_connection_id="conn-b", is_owner=False,
            reply_to_message_id=None, timestamp=base + 50,
        ))

        self.assertEqual(await self.db.get_business_owners(), [OWNER_ID, 333])
        chats, total = await self.db.get_log_chats(limit=6, offset=0)
        self.assertEqual(total, 7)
        self.assertEqual([int(c["chat_id"]) for c in chats], [207, 206, 205, 204, 203, 202])
        self.assertEqual(int(chats[0]["owner_id"]), 333)
        self.assertEqual(chats[0]["owner_username"], "owner2")
        self.assertEqual(chats[0]["owner_name"], "Второй Владелец")
        self.assertEqual(chats[0]["peer_name"], "Пир 207")
        self.assertEqual(chats[0]["peer_username"], "peer207")
        self.assertEqual(chats[1]["peer_name"], "Друг 206")
        self.assertEqual(chats[1]["peer_username"], "")

        group_id = -100999
        service = app.BusinessLogger(
            self.bot, self.db, OWNER_ID, bot_username="test_bot",
            log_channel_id=group_id,
        )

        # Strangers and other owners cannot use /chats.
        await service.handle_chats_command(make_message(
            600, sender_id=333, chat_id=333, text="/chats",
        ))
        self.bot.send_message.assert_not_awaited()

        # Owner in an unrelated chat gets nothing.
        await service.handle_chats_command(make_message(
            601, sender_id=OWNER_ID, chat_id=999, text="/chats",
        ))
        self.bot.send_message.assert_not_awaited()

        # Owner in DM receives the chat list (silently).
        await service.handle_chats_command(make_message(
            602, sender_id=OWNER_ID, chat_id=OWNER_ID, text="/chats",
        ))
        call = self.bot.send_message.await_args
        self.assertEqual(call.kwargs["chat_id"], OWNER_ID)
        self.assertTrue(call.kwargs["disable_notification"])
        text = call.kwargs["text"]
        self.assertIn("Все переписки", text)
        self.assertIn("Всего чатов: <b>7</b>", text)
        self.assertIn("страница 1/2", text)
        self.assertIn("<code>@owner2</code>", text)
        self.assertIn("Пир 207 · <code>@peer207</code>", text)
        kb = call.kwargs["reply_markup"].inline_keyboard
        callbacks = [btn.callback_data for row in kb for btn in row]
        self.assertEqual(callbacks[:6], [
            "lc:o:333:207", "lc:o:111:206", "lc:o:111:205",
            "lc:o:111:204", "lc:o:111:203", "lc:o:111:202",
        ])
        self.assertEqual(callbacks[-2:], ["lc:l:1", "lc:close"])
        self.bot.send_message.reset_mock()

        # Owner in the log supergroup can also send /chats.
        await service.handle_chats_command(make_message(
            603, sender_id=OWNER_ID, chat_id=group_id, text="/chats",
        ))
        call = self.bot.send_message.await_args
        self.assertEqual(call.kwargs["chat_id"], group_id)
        self.assertTrue(call.kwargs["disable_notification"])
        self.bot.send_message.reset_mock()

        # Next page edits the message in place.
        cb = self._callback("lc:l:1")
        await service.handle_log_callback(cb)
        cb.answer.assert_awaited()
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertIn("страница 2/2", edit["text"])
        self.assertIn("Друг 201", edit["text"])
        kb = edit["reply_markup"].inline_keyboard
        callbacks = [btn.callback_data for row in kb for btn in row]
        self.assertEqual(callbacks, ["lc:o:111:201", "lc:l:0", "lc:close"])
        self.bot.edit_message_text.reset_mock()

        # Non-owner pressing list buttons is rejected.
        cb = self._callback("lc:l:0", user_id=333)
        await service.handle_log_callback(cb)
        cb.answer.assert_awaited_once_with("Недоступно.", show_alert=True)
        self.bot.edit_message_text.assert_not_awaited()

        # Close deletes the viewer/list message.
        cb = self._callback("lc:close")
        await service.handle_log_callback(cb)
        cb.answer.assert_awaited()
        self.bot.delete_message.assert_awaited_once_with(chat_id=OWNER_ID, message_id=90)

        # Payload parser edge cases.
        self.assertEqual(app.parse_log_list_payload("lc:l:2"), 2)
        for bad in [None, "lc:l:x", "lc:l:-1", "lc:l:1:2", "lc:o:1:2"]:
            self.assertIsNone(app.parse_log_list_payload(bad))
        self.assertEqual(app.parse_log_open_payload("lc:o:111:-100123"), (111, -100123))
        self.assertEqual(app.parse_log_view_payload("lc:v:111:-100123:2"), (111, -100123, 2))
        self.assertEqual(app.parse_log_copy_payload("lc:c:111:222:5:1"), (111, 222, 5, 1))
        for bad in [None, "lc:o:111", "lc:o:x:222", "lc:v:1:2:-1",
                    "lc:c:1:2:3", "lc:c:1:2:x:0"]:
            self.assertIsNone(
                app.parse_log_open_payload(bad)
                or app.parse_log_view_payload(bad)
                or app.parse_log_copy_payload(bad)
            )

    async def test_75_log_viewer_copy_and_restrictions(self):
        from types import SimpleNamespace

        await self.db.save_connection(SimpleNamespace(
            id=CONN_ID, user=SimpleNamespace(id=OWNER_ID),
            user_chat_id=OWNER_ID, is_enabled=True,
        ))
        await self.db.upsert_profile(
            OWNER_ID, username="owner_nick", full_name="Владелец Аккаунта"
        )
        await self.db.upsert_profile(
            CHAT_ID, username="peer_nick", full_name="Иван Секретный"
        )
        base = 1_700_200_000
        for mid in range(1, 6):
            is_owner = mid == 5
            text = (
                "Привет @peer_nick и <тег>"
                if is_owner else f"Текст {mid} @peer_nick"
            )
            await self.db.upsert_message(app.ParsedMessage(
                chat_id=CHAT_ID, message_id=mid,
                sender_id=OWNER_ID if is_owner else CHAT_ID,
                sender_name="Владелец Аккаунта" if is_owner else "Иван Секретный",
                msg_type="text", text=text, file_id=None,
                business_connection_id=CONN_ID, is_owner=is_owner,
                reply_to_message_id=None, timestamp=base + mid,
            ))
        await self.db.upsert_message(app.ParsedMessage(
            chat_id=CHAT_ID, message_id=6, sender_id=CHAT_ID,
            sender_name="Иван Секретный", msg_type="photo",
            text="фото @peer_nick", file_id="photo_big",
            business_connection_id=CONN_ID, is_owner=False,
            reply_to_message_id=None, timestamp=base + 6,
        ))

        group_id = -1004352981142
        service = app.BusinessLogger(
            self.bot, self.db, OWNER_ID, bot_username="test_bot",
            log_channel_id=group_id,
        )

        def group_cb(data, user_id=OWNER_ID):
            return SimpleNamespace(
                data=data,
                from_user=SimpleNamespace(id=user_id),
                message=SimpleNamespace(
                    chat=SimpleNamespace(id=group_id), message_id=555
                ),
                answer=AsyncMock(),
            )

        # Non-owner cannot open chats or copy messages.
        cb = group_cb(f"lc:o:{OWNER_ID}:{CHAT_ID}", user_id=333)
        await service.handle_log_callback(cb)
        cb.answer.assert_awaited_once_with("Недоступно.", show_alert=True)
        self.bot.send_message.assert_not_awaited()

        # Owner opens the chat: a new silent viewer message is posted.
        cb = group_cb(f"lc:o:{OWNER_ID}:{CHAT_ID}")
        await service.handle_log_callback(cb)
        call = self.bot.send_message.await_args
        self.assertEqual(call.kwargs["chat_id"], group_id)
        self.assertTrue(call.kwargs["disable_notification"])
        viewer = call.kwargs["text"]
        self.assertIn("💬 <b>Переписка</b>", viewer)
        self.assertIn("Владелец Аккаунта · <code>@owner_nick</code>", viewer)
        self.assertIn("Иван Секретный · <code>@peer_nick</code>", viewer)
        self.assertIn("страница 1/2", viewer)
        self.assertIn("1. <b>👥 Собеседник</b>", viewer)
        self.assertIn("2. <b>🔌 Владелец</b>", viewer)
        self.assertIn("Привет @\u200bpeer_nick", viewer)
        self.assertNotIn("Привет @peer_nick", viewer)
        kb = call.kwargs["reply_markup"].inline_keyboard
        callbacks = [btn.callback_data for row in kb for btn in row]
        self.assertEqual(callbacks[:3], [
            f"lc:c:{OWNER_ID}:{CHAT_ID}:6:0",
            f"lc:c:{OWNER_ID}:{CHAT_ID}:5:0",
            f"lc:c:{OWNER_ID}:{CHAT_ID}:4:0",
        ])
        self.assertIn(f"lc:v:{OWNER_ID}:{CHAT_ID}:1", callbacks)
        self.assertIn("lc:l:0", callbacks)
        self.assertIn("lc:close", callbacks)
        self.bot.send_message.reset_mock()

        # Older page edits the viewer in place.
        cb = group_cb(f"lc:v:{OWNER_ID}:{CHAT_ID}:1")
        await service.handle_log_callback(cb)
        edit = self.bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["chat_id"], group_id)
        self.assertEqual(edit["message_id"], 555)
        self.assertIn("страница 2/2", edit["text"])
        self.assertIn("4. <b>👥 Собеседник</b>", edit["text"])
        self.assertIn("6. <b>👥 Собеседник</b>", edit["text"])
        kb = edit["reply_markup"].inline_keyboard
        callbacks = [btn.callback_data for row in kb for btn in row]
        self.assertIn(f"lc:v:{OWNER_ID}:{CHAT_ID}:0", callbacks)
        self.assertIn(f"lc:c:{OWNER_ID}:{CHAT_ID}:1:1", callbacks)
        self.bot.edit_message_text.reset_mock()

        # If editing fails, a new silent viewer message is sent.
        self.bot.edit_message_text.side_effect = RuntimeError("message is too old")
        await service.handle_log_callback(group_cb(f"lc:v:{OWNER_ID}:{CHAT_ID}:1"))
        call = self.bot.send_message.await_args
        self.assertEqual(call.kwargs["chat_id"], group_id)
        self.assertTrue(call.kwargs["disable_notification"])
        self.assertIn("страница 2/2", call.kwargs["text"])
        self.bot.edit_message_text.side_effect = None
        self.bot.send_message.reset_mock()

        # Copy saved text message: silent, mentions neutralized, buttons kept.
        cb = group_cb(f"lc:c:{OWNER_ID}:{CHAT_ID}:5:0")
        await service.handle_log_callback(cb)
        call = self.bot.send_message.await_args
        self.assertEqual(call.kwargs["chat_id"], group_id)
        self.assertTrue(call.kwargs["disable_notification"])
        copied = call.kwargs["text"]
        self.assertIn("📋 <b>Из сохранённых сообщений</b>", copied)
        self.assertIn("Привет @\u200bpeer_nick и &lt;тег&gt;", copied)
        self.assertNotIn("Привет @peer_nick", copied)
        kb = call.kwargs["reply_markup"].inline_keyboard
        callbacks = [btn.callback_data for row in kb for btn in row]
        self.assertEqual(callbacks, [f"lc:o:{OWNER_ID}:{CHAT_ID}", "lc:l:0"])
        cb.answer.assert_awaited_once_with("✅ Скопировано")
        self.bot.send_message.reset_mock()

        # Copy saved media message via send_photo (silent + neutralized cap).
        cb = group_cb(f"lc:c:{OWNER_ID}:{CHAT_ID}:6:0")
        await service.handle_log_callback(cb)
        photo_call = self.bot.send_photo.await_args
        self.assertEqual(photo_call.kwargs["chat_id"], group_id)
        self.assertEqual(photo_call.kwargs["photo"], "photo_big")
        self.assertTrue(photo_call.kwargs["disable_notification"])
        self.assertIn("Из сохранённых сообщений", photo_call.kwargs["caption"])
        self.assertIn("фото @\u200bpeer_nick", photo_call.kwargs["caption"])
        self.assertIn("reply_markup", photo_call.kwargs)
        cb.answer.assert_awaited_once_with("✅ Скопировано")
        self.bot.send_photo.reset_mock()

        # Not found / stale buttons return clear alerts.
        cb = group_cb(f"lc:c:{OWNER_ID}:{CHAT_ID}:999:0")
        await service.handle_log_callback(cb)
        self.assertTrue(cb.answer.await_args.kwargs.get("show_alert"))
        self.assertIn("не найдено", cb.answer.await_args.args[0])
        cb = group_cb(f"lc:o:{OWNER_ID}:999")
        await service.handle_log_callback(cb)
        self.assertTrue(cb.answer.await_args.kwargs.get("show_alert"))
        self.assertIn("не найден", cb.answer.await_args.args[0])

        # Copy send failure is reported to the owner.
        self.bot.send_message.reset_mock()
        self.bot.send_message.side_effect = RuntimeError("no access")
        cb = group_cb(f"lc:c:{OWNER_ID}:{CHAT_ID}:5:0")
        await service.handle_log_callback(cb)
        self.assertTrue(cb.answer.await_args.kwargs.get("show_alert"))
        self.assertIn("Не удалось", cb.answer.await_args.args[0])
        self.bot.send_message.side_effect = None


if __name__ == "__main__":
    unittest.main(verbosity=2)
