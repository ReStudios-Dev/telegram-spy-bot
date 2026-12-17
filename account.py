"""
Второй способ слежки — вход в аккаунт (userbot на Telethon, MTProto).

Работает так же, как «Автоматизация чатов», но через собственную сессию аккаунта,
поэтому события приходят мгновенно. Строго пассивно:
  • НИКОГДА не помечает сообщения прочитанными;
  • НИКОГДА не трогает статус «в сети / не в сети»;
  • следит только за личными чатами 1-на-1 (не группы, не каналы, не боты);
  • медиа с таймером / «на 1 просмотр» скачивается и присылается владельцу сразу.

Логин идёт через чат с ботом: телефон → код → (при необходимости) пароль 2FA.
"""

import logging
import os

from aiogram import Bot
from aiogram.types import BufferedInputFile
from telethon import TelegramClient, events
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession
from telethon.tl.types import User

import bot as B  # who / quote / MEDIA_NAMES / FILENAMES / _send — bot уже загружен к моменту импорта

log = logging.getLogger("spybot.account")

API_ID = int(os.getenv("API_ID", "21104759"))
API_HASH = os.getenv("API_HASH", "63054ebb9e5a654526fc5dc16352c73e")
MEDIA_LIMIT = int(os.getenv("ACCOUNT_MEDIA_LIMIT", str(50 * 1024 * 1024)))  # 50 МБ


def ns(owner: int) -> str:
    """Пространство имён для хранилища (чтобы не путать с business-подключениями)."""
    return f"user:{owner}"


def sender_name(user: "User | None") -> str:
    if user is None:
        return "Неизвестный"
    name = " ".join(filter(None, [user.first_name, user.last_name])) or "Без имени"
    if getattr(user, "username", None):
        name += f" (@{user.username})"
    return name


def media_kind(msg) -> tuple[str | None, bool]:
    """Возвращает (вид медиа, есть ли таймер/1 просмотр)."""
    ttl = getattr(getattr(msg, "media", None), "ttl_seconds", None)
    timed = ttl is not None
    if msg.photo:
        return "photo", timed
    if msg.video_note:
        return "video_note", timed
    if msg.video:
        return "video", timed
    if msg.voice:
        return "voice", timed
    if msg.audio:
        return "audio", timed
    if msg.gif:
        return "animation", timed
    if msg.sticker:
        return "sticker", timed
    if msg.document:
        return "document", timed
    return None, False


class AccountManager:
    def __init__(self, storage, bot: Bot):
        self.storage = storage
        self.bot = bot
        self.clients: dict[int, TelegramClient] = {}
        self.pending: dict[int, dict] = {}  # owner -> {client, phone, hash}

    # ------------------------------------------------------- запуск сохранённых сессий
    async def start_saved(self) -> None:
        for owner, session in self.storage.get_all_sessions():
            if self.storage.get_method(owner) != "account":
                continue
            try:
                client = TelegramClient(StringSession(session), API_ID, API_HASH)
                await client.connect()
                if not await client.is_user_authorized():
                    log.warning("Сессия %s недействительна, пропускаю", owner)
                    await client.disconnect()
                    continue
                self._attach(owner, client)
                log.info("Аккаунт-слежка возобновлена для %s", owner)
            except Exception as e:  # noqa: BLE001
                log.warning("Не удалось поднять сессию %s: %s", owner, e)

    # ------------------------------------------------------- логин
    async def begin_login(self, owner: int, phone: str):
        await self.stop(owner)  # на всякий случай
        client = TelegramClient(StringSession(), API_ID, API_HASH)
        await client.connect()
        sent = await client.send_code_request(phone)
        self.pending[owner] = {"client": client, "phone": phone, "hash": sent.phone_code_hash}
        return sent

    async def submit_code(self, owner: int, code: str) -> "User":
        p = self.pending[owner]
        await p["client"].sign_in(p["phone"], code, phone_code_hash=p["hash"])
        return await self._finalize(owner)

    async def submit_password(self, owner: int, password: str) -> "User":
        p = self.pending[owner]
        await p["client"].sign_in(password=password)
        return await self._finalize(owner)

    async def _finalize(self, owner: int) -> "User":
        p = self.pending.pop(owner)
        client = p["client"]
        me = await client.get_me()
        self.storage.save_session(owner, client.session.save(), p["phone"])
        self.storage.set_method(owner, "account")
        self._attach(owner, client)
        log.info("Логин выполнен: owner=%s account=%s", owner, me.id)
        return me

    async def cancel_login(self, owner: int) -> None:
        p = self.pending.pop(owner, None)
        if p:
            try:
                await p["client"].disconnect()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------- остановка
    async def stop(self, owner: int) -> None:
        await self.cancel_login(owner)
        client = self.clients.pop(owner, None)
        if client:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass

    def is_active(self, owner: int) -> bool:
        return owner in self.clients

    def has_session(self, owner: int) -> bool:
        return self.storage.get_session(owner) is not None

    # ------------------------------------------------------- обработчики событий
    def _attach(self, owner: int, client: TelegramClient) -> None:
        self.clients[owner] = client
        client.add_event_handler(
            self._make_new(owner), events.NewMessage(incoming=True, func=lambda e: e.is_private)
        )
        client.add_event_handler(
            self._make_edit(owner), events.MessageEdited(incoming=True, func=lambda e: e.is_private)
        )
        client.add_event_handler(self._make_delete(owner), events.MessageDeleted)

    @staticmethod
    def _is_person(sender) -> bool:
        return isinstance(sender, User) and not sender.bot and not sender.is_self

    def _make_new(self, owner: int):
        async def handler(event):
            msg = event.message
            sender = await event.get_sender()
            if not self._is_person(sender):
                return
            kind, timed = media_kind(msg)
            self.storage.save_raw(
                ns(owner), event.chat_id, msg.id, sender.id, sender_name(sender), msg.message, kind
            )
            if timed and kind:
                await self._deliver_timed(owner, event, msg, sender, kind)

        return handler

    def _make_edit(self, owner: int):
        async def handler(event):
            msg = event.message
            sender = await event.get_sender()
            if not self._is_person(sender):
                return
            old = self.storage.get_message(ns(owner), event.chat_id, msg.id)
            kind, _ = media_kind(msg)
            new_text = msg.message
            old_text = old["text"] if old else None
            self.storage.save_raw(
                ns(owner), event.chat_id, msg.id, sender.id, sender_name(sender), new_text, kind
            )
            if old and old_text == new_text:
                return
            text = (
                "✏️ <b>Сообщение изменено</b>\n"
                f"👤 {B.who(sender_name(sender), sender.id)}\n\n"
                f"<b>Было:</b>\n{B.quote(old_text) if old else '<i>(пришло до входа в аккаунт)</i>'}\n"
                f"<b>Стало:</b>\n{B.quote(new_text)}"
            )
            await self.bot.send_message(owner, text)

        return handler

    def _make_delete(self, owner: int):
        async def handler(event):
            for mid in event.deleted_ids:
                rows = self.storage.get_messages_by_id(ns(owner), mid)
                for old in rows:
                    header = f"🗑 <b>Сообщение удалено</b>\n👤 {B.who(old['from_name'], old['from_id'])}\n"
                    body = ""
                    if old["media_kind"]:
                        body += B.MEDIA_NAMES.get(old["media_kind"], "медиа")
                        body += " <i>(медиа уже удалено, доступен только текст)</i>\n"
                    body += B.quote(old["text"])
                    await self.bot.send_message(owner, header + "\n" + body)
                    self.storage.delete_message(ns(owner), old["chat_id"], mid)

        return handler

    # ------------------------------------------------------- доставка медиа с таймером
    async def _deliver_timed(self, owner: int, event, msg, sender, kind: str) -> None:
        if not self.storage.mark_delivered(ns(owner), event.chat_id, msg.id):
            return
        size = getattr(getattr(msg, "file", None), "size", None) or 0
        caption = (
            f"⏱ <b>Сохранено медиа с таймером</b> ({B.MEDIA_NAMES.get(kind, kind)})\n"
            f"👤 От: {B.who(sender_name(sender), sender.id)}"
        )
        if msg.message:
            caption += "\n" + B.quote(msg.message)
        caption = caption[:1024]
        if size > MEDIA_LIMIT:
            await self.bot.send_message(
                owner, caption + f"\n\n<i>⚠️ Файл {size // 1024 // 1024} МБ больше лимита 50 МБ — не скачан.</i>"
            )
            return
        try:
            data = await msg.download_media(file=bytes)
            await B._send(
                self.bot, owner, kind, BufferedInputFile(data, B.FILENAMES.get(kind, "file")), caption
            )
        except Exception as e:  # noqa: BLE001
            log.warning("Не скачал медиа с таймером: %s", e)
            await self.bot.send_message(owner, caption + "\n\n<i>⚠️ Медиа скачать не удалось.</i>")
