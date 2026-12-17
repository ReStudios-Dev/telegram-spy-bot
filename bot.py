"""
Spy-bot для Telegram. Следит за личными чатами 1-на-1 владельца и присылает ему в ЛС,
если собеседник ИЗМЕНИЛ / УДАЛИЛ сообщение или прислал медиа с таймером / на 1 просмотр.

Два способа подключения (выбор в /start, можно менять на ходу):
  🅰️ «Автоматизация чатов» — официальный Bot API (business_connection), этот файл;
  🅱️ «Вход в аккаунт» — userbot на Telethon (account.py), события приходят мгновенно.
"""

import asyncio
import base64
import html
import logging
import os
import sqlite3
import time
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from telethon.errors import SessionPasswordNeededError

from aiogram.types import (
    BufferedInputFile,
    BusinessConnection,
    BusinessMessagesDeleted,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

BASE_DIR = Path(__file__).parent
DB_PATH = os.getenv("DB_PATH", str(BASE_DIR / "spybot.db"))
KEEP_DAYS = int(os.getenv("KEEP_DAYS", "30"))  # сколько дней хранить сообщения
# Открывает «Изменить профиль» — там внизу кнопка «Автоматизация чатов»
PROFILE_SETTINGS_URL = "tg://settings/edit_profile"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("spybot")


# ---------------------------------------------------------------- .env loader
def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


# ---------------------------------------------------------------- storage
class Storage:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS connections (
                connection_id TEXT PRIMARY KEY,
                owner_id      INTEGER NOT NULL,
                enabled       INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                connection_id TEXT    NOT NULL,
                chat_id       INTEGER NOT NULL,
                message_id    INTEGER NOT NULL,
                from_id       INTEGER,
                from_name     TEXT,
                text          TEXT,
                media_kind    TEXT,
                file_id       TEXT,
                created_at    INTEGER NOT NULL,
                PRIMARY KEY (connection_id, chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS delivered (
                connection_id TEXT    NOT NULL,
                chat_id       INTEGER NOT NULL,
                message_id    INTEGER NOT NULL,
                PRIMARY KEY (connection_id, chat_id, message_id)
            );
            CREATE TABLE IF NOT EXISTS settings (
                owner_id INTEGER PRIMARY KEY,
                method   TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                owner_id INTEGER PRIMARY KEY,
                session  TEXT NOT NULL,
                phone    TEXT
            );
            """
        )
        self.db.commit()

    # ---- выбор способа слежки: 'business' | 'account'
    def set_method(self, owner_id: int, method: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (owner_id, method))
        self.db.commit()

    def get_method(self, owner_id: int) -> str | None:
        row = self.db.execute(
            "SELECT method FROM settings WHERE owner_id = ?", (owner_id,)
        ).fetchone()
        return row["method"] if row else None

    # ---- сессии аккаунта (Telethon)
    def save_session(self, owner_id: int, session: str, phone: str | None) -> None:
        self.db.execute("INSERT OR REPLACE INTO sessions VALUES (?, ?, ?)", (owner_id, session, phone))
        self.db.commit()

    def get_session(self, owner_id: int) -> str | None:
        row = self.db.execute(
            "SELECT session FROM sessions WHERE owner_id = ?", (owner_id,)
        ).fetchone()
        return row["session"] if row else None

    def get_all_sessions(self) -> list[tuple[int, str]]:
        return [(r["owner_id"], r["session"]) for r in self.db.execute("SELECT owner_id, session FROM sessions")]

    def delete_session(self, owner_id: int) -> None:
        self.db.execute("DELETE FROM sessions WHERE owner_id = ?", (owner_id,))
        self.db.commit()

    # connections
    def save_connection(self, connection_id: str, owner_id: int, enabled: bool) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO connections VALUES (?, ?, ?)",
            (connection_id, owner_id, int(enabled)),
        )
        self.db.commit()

    def get_owner(self, connection_id: str) -> int | None:
        row = self.db.execute(
            "SELECT owner_id FROM connections WHERE connection_id = ? AND enabled = 1",
            (connection_id,),
        ).fetchone()
        return row["owner_id"] if row else None

    # messages
    def save_message(self, connection_id: str, m: Message) -> None:
        kind, file_id = extract_media(m)
        self.db.execute(
            "INSERT OR REPLACE INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                connection_id,
                m.chat.id,
                m.message_id,
                m.from_user.id if m.from_user else None,
                user_name(m),
                m.text or m.caption,
                kind,
                file_id,
                int(time.time()),
            ),
        )
        self.db.commit()

    def save_raw(
        self,
        connection_id: str,
        chat_id: int,
        message_id: int,
        from_id: int | None,
        from_name: str | None,
        text: str | None,
        media_kind: str | None,
    ) -> None:
        """Сохранение без aiogram-Message (для userbot-а на Telethon)."""
        self.db.execute(
            "INSERT OR REPLACE INTO messages VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (connection_id, chat_id, message_id, from_id, from_name, text, media_kind, None, int(time.time())),
        )
        self.db.commit()

    def get_message(self, connection_id: str, chat_id: int, message_id: int) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM messages WHERE connection_id = ? AND chat_id = ? AND message_id = ?",
            (connection_id, chat_id, message_id),
        ).fetchone()

    def get_messages_by_id(self, connection_id: str, message_id: int) -> list[sqlite3.Row]:
        """Удаление по user-API приходит без chat_id — ищем по message_id."""
        return self.db.execute(
            "SELECT * FROM messages WHERE connection_id = ? AND message_id = ?",
            (connection_id, message_id),
        ).fetchall()

    def delete_message(self, connection_id: str, chat_id: int, message_id: int) -> None:
        self.db.execute(
            "DELETE FROM messages WHERE connection_id = ? AND chat_id = ? AND message_id = ?",
            (connection_id, chat_id, message_id),
        )
        self.db.commit()

    # уже присланные владельцу медиа с таймером (чтобы не дублировать)
    def mark_delivered(self, connection_id: str, chat_id: int, message_id: int) -> bool:
        """True, если отметили впервые; False — уже было доставлено."""
        cur = self.db.execute(
            "INSERT OR IGNORE INTO delivered VALUES (?, ?, ?)", (connection_id, chat_id, message_id)
        )
        self.db.commit()
        return cur.rowcount == 1

    def cleanup(self) -> None:
        border = int(time.time()) - KEEP_DAYS * 86400
        self.db.execute("DELETE FROM messages WHERE created_at < ?", (border,))
        self.db.commit()


# ---------------------------------------------------------------- helpers
MEDIA_NAMES = {
    "photo": "📷 фото",
    "video": "🎬 видео",
    "video_note": "⭕ кружок",
    "voice": "🎤 голосовое",
    "audio": "🎵 аудио",
    "document": "📎 файл",
    "animation": "🎞 GIF",
    "sticker": "🩷 стикер",
}


def extract_media(m: Message) -> tuple[str | None, str | None]:
    if m.photo:
        return "photo", m.photo[-1].file_id
    for kind in ("video", "video_note", "voice", "audio", "animation", "document", "sticker"):
        obj = getattr(m, kind, None)
        if obj:
            return kind, obj.file_id
    return None, None


def user_name(m: Message) -> str:
    u = m.from_user
    if not u:
        return m.chat.full_name or "Неизвестный"
    return u.full_name + (f" (@{u.username})" if u.username else "")


def who(name: str | None, user_id: int | None) -> str:
    name = html.escape(name or "Неизвестный")
    return f'<a href="tg://user?id={user_id}">{name}</a>' if user_id else name


def quote(text: str | None) -> str:
    if not text:
        return "<i>(без текста)</i>"
    return f"<blockquote>{html.escape(text[:3500])}</blockquote>"


# Тип файла зашит в начало file_id (формат TDLib). 22–25 — медиа с таймером / «1 просмотр».
SELF_DESTRUCT_TYPES = {22: "photo", 23: "video", 24: "video_note", 25: "voice"}
FILENAMES = {
    "photo": "photo.jpg",
    "video": "video.mp4",
    "video_note": "video_note.mp4",
    "voice": "voice.ogg",
    "audio": "audio.mp3",
    "animation": "animation.mp4",
    "document": "file",
    "sticker": "sticker.webp",
}


def file_type_id(file_id: str) -> int | None:
    try:
        raw = base64.urlsafe_b64decode(file_id + "=" * (-len(file_id) % 4))
    except Exception:  # noqa: BLE001
        return None
    out, i = bytearray(), 0
    while i < len(raw):  # RLE: 0x00 N -> N нулевых байт
        if raw[i] == 0 and i + 1 < len(raw):
            out += b"\0" * raw[i + 1]
            i += 2
        else:
            out.append(raw[i])
            i += 1
    if len(out) < 4:
        return None
    return int.from_bytes(out[:4], "little") & 0x00FFFFFF  # срезаем флаги web/file_reference


def is_self_destructing(file_id: str | None) -> bool:
    return bool(file_id) and file_type_id(file_id) in SELF_DESTRUCT_TYPES


async def _send(bot: Bot, chat_id: int, kind: str, media, caption: str | None) -> None:
    if kind in ("sticker", "video_note"):  # без подписи
        await getattr(bot, f"send_{kind}")(chat_id, media)
        if caption:
            await bot.send_message(chat_id, caption)
    else:
        await getattr(bot, f"send_{kind}")(chat_id, media, caption=caption)


async def send_media(bot: Bot, chat_id: int, kind: str, file_id: str, caption: str | None = None) -> bool:
    """Шлёт медиа по file_id. Если нельзя (медиа с таймером) — скачивает и загружает заново."""
    if not is_self_destructing(file_id):
        try:
            await _send(bot, chat_id, kind, file_id, caption)
            return True
        except Exception as e:  # noqa: BLE001
            log.info("Пересылка по file_id не удалась (%s), пробую скачать", e)
    try:
        buf = await bot.download(file_id)
        data = buf.read()
        await _send(bot, chat_id, kind, BufferedInputFile(data, FILENAMES.get(kind, "file")), caption)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось переслать медиа %s: %s", kind, e)
        await bot.send_message(
            chat_id, (caption or "") + "\n\n<i>⚠️ Медиа переслать не удалось (Telegram не отдал файл).</i>"
        )
        return False


async def resolve_owner(bot: Bot, storage: Storage, connection_id: str) -> int | None:
    owner = storage.get_owner(connection_id)
    if owner:
        return owner
    try:  # бот мог быть перезапущен с пустой базой — спросим у Telegram
        conn = await bot.get_business_connection(connection_id)
    except Exception:  # noqa: BLE001
        return None
    storage.save_connection(conn.id, conn.user_chat_id, conn.is_enabled)
    return conn.user_chat_id if conn.is_enabled else None


# ---------------------------------------------------------------- texts / keyboards
CHOOSE = (
    "👋 <b>Привет! Я слежу за твоими личными чатами 1-на-1.</b>\n\n"
    "Когда собеседник <b>изменит</b>, <b>удалит</b> сообщение или пришлёт "
    "<b>фото/видео с таймером или на 1 просмотр</b> — пришлю тебе сюда.\n\n"
    "<b>Выбери способ подключения:</b>\n\n"
    "🅰️ <b>Автоматизация чатов</b> — официальный способ Telegram. "
    "Подключаешь бота в настройках профиля, ничего не вводишь. Безопаснее.\n\n"
    "🅱️ <b>Вход в аккаунт</b> — вхожу в твой аккаунт по номеру и коду (как новое устройство). "
    "События приходят мгновенно. Я <b>не</b> помечаю сообщения прочитанными и <b>не</b> меняю статус «в сети».\n\n"
    "Способ можно сменить в любой момент — жми /start."
)

INSTRUCTION = (
    "🅰️ <b>Автоматизация чатов</b>\n\n"
    "<b>📲 Как подключить:</b>\n"
    "1. Нажми кнопку «⚙️ Открыть профиль» ниже\n"
    "   (или вручную: <i>Настройки → Изменить профиль</i>).\n"
    "2. Пролистай вниз и открой <b>«Автоматизация чатов»</b>.\n"
    "3. Вставь мой юзернейм: <code>@{username}</code> и выбери его.\n"
    "4. В доступе к чатам выбери <b>все личные чаты</b> (или нужные).\n"
    "5. Сохрани — я сразу напишу «✅ Всё ок».\n\n"
    "ℹ️ Я вижу только сообщения, полученные <b>после</b> подключения."
)

ASK_PHONE = (
    "🅱️ <b>Вход в аккаунт</b>\n\n"
    "Пришли номер телефона аккаунта в международном формате, например "
    "<code>+380991234567</code>.\n\n"
    "⚠️ Это вход в твой аккаунт как с нового устройства. Отменить — /cancel."
)

ASK_CODE = (
    "📩 Telegram прислал код подтверждения в твой аккаунт.\n\n"
    "⚠️ <b>Важно:</b> если прислать код обычными цифрами, Telegram его сбросит. "
    "Пришли его <b>с дефисами</b> между цифрами, например <code>2-2-3-4-5</code>.\n\n"
    "Отменить — /cancel."
)

ASK_PASSWORD = "🔑 На аккаунте включён пароль (2FA). Пришли его. Отменить — /cancel."


def account_ok(me) -> str:
    name = " ".join(filter(None, [me.first_name, me.last_name])) or "аккаунт"
    return (
        f"✅ <b>Всё ок! Вошёл в аккаунт {html.escape(name)}.</b>\n\n"
        "Теперь ловлю изменения, удаления и медиа с таймером в личных чатах — мгновенно.\n"
        "Статус «в сети» не меняю, сообщения прочитанными не помечаю.\n\n"
        "Сменить способ или выйти — /start."
    )


class Login(StatesGroup):
    phone = State()
    code = State()
    password = State()


def choose_keyboard(storage: "Storage", owner: int) -> InlineKeyboardMarkup:
    method = storage.get_method(owner)
    a = "🅰️ Автоматизация чатов" + (" ✅" if method == "business" else "")
    b = "🅱️ Вход в аккаунт" + (" ✅" if method == "account" else "")
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=a, callback_data="method:business")],
            [InlineKeyboardButton(text=b, callback_data="method:account")],
        ]
    )


def business_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⚙️ Открыть профиль", url=PROFILE_SETTINGS_URL)],
            [InlineKeyboardButton(text="❓ Проверить подключение", callback_data="check")],
            [InlineKeyboardButton(text="🔄 Сменить способ", callback_data="back")],
        ]
    )


async def deliver_timed(bot: Bot, storage: Storage, owner: int, cid: str, m: Message) -> None:
    """Присылает владельцу медиа с таймером (один раз на сообщение)."""
    kind, file_id = extract_media(m)
    if not file_id or not storage.mark_delivered(cid, m.chat.id, m.message_id):
        return
    caption = f"⏱ <b>Сохранено медиа с таймером</b> ({MEDIA_NAMES[kind]})\n👤 От: {who(user_name(m), m.from_user.id if m.from_user else None)}"
    if m.caption:
        caption += "\n" + quote(m.caption)
    await send_media(bot, owner, kind, file_id, caption[:1024])


# ---------------------------------------------------------------- handlers
def build_router(storage: Storage, accounts) -> Router:
    router = Router()

    async def show_business(target: Message, bot: Bot) -> None:
        me = await bot.get_me()
        await target.answer(INSTRUCTION.format(username=me.username), reply_markup=business_keyboard())

    # ---- выбор способа
    @router.message(CommandStart())
    @router.message(Command("help"))
    async def start(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(CHOOSE, reply_markup=choose_keyboard(storage, message.from_user.id))

    @router.message(Command("cancel"))
    async def cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await accounts.cancel_login(message.from_user.id)
        await message.answer("Отменено. /start — начать заново.")

    @router.callback_query(F.data == "back")
    async def back(cb: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await cb.message.answer(CHOOSE, reply_markup=choose_keyboard(storage, cb.from_user.id))
        await cb.answer()

    @router.callback_query(F.data == "method:business")
    async def pick_business(cb: CallbackQuery, state: FSMContext, bot: Bot) -> None:
        await state.clear()
        await accounts.stop(cb.from_user.id)  # остановить userbot, если был
        storage.set_method(cb.from_user.id, "business")
        await show_business(cb.message, bot)
        await cb.answer()

    @router.callback_query(F.data == "method:account")
    async def pick_account(cb: CallbackQuery, state: FSMContext) -> None:
        owner = cb.from_user.id
        if accounts.is_active(owner):
            await cb.message.answer(
                "🅱️ Аккаунт уже подключён и работает.\n"
                "Войти заново — пришли /relogin. Сменить способ — /start.",
            )
            await cb.answer()
            return
        await state.set_state(Login.phone)
        await cb.message.answer(ASK_PHONE)
        await cb.answer()

    @router.message(Command("relogin"))
    async def relogin(message: Message, state: FSMContext) -> None:
        await accounts.stop(message.from_user.id)
        await state.set_state(Login.phone)
        await message.answer(ASK_PHONE)

    # ---- шаги логина
    @router.message(Login.phone)
    async def got_phone(message: Message, state: FSMContext) -> None:
        phone = "".join(c for c in (message.text or "") if c.isdigit() or c == "+")
        if len(phone) < 8:
            await message.answer("Не похоже на номер. Пришли в формате <code>+380991234567</code>.")
            return
        await message.answer("⏳ Запрашиваю код…")
        try:
            await accounts.begin_login(message.from_user.id, phone)
        except Exception as e:  # noqa: BLE001
            await state.clear()
            await message.answer(f"❌ Не удалось отправить код: <code>{html.escape(str(e))}</code>\n/start — заново.")
            return
        await state.set_state(Login.code)
        await message.answer(ASK_CODE)

    @router.message(Login.code)
    async def got_code(message: Message, state: FSMContext) -> None:
        code = "".join(c for c in (message.text or "") if c.isdigit())
        try:
            me = await accounts.submit_code(message.from_user.id, code)
        except SessionPasswordNeededError:
            await state.set_state(Login.password)
            await message.answer(ASK_PASSWORD)
            return
        except Exception as e:  # noqa: BLE001
            await message.answer(
                f"❌ Код не подошёл: <code>{html.escape(str(e))}</code>\n"
                "Пришли код ещё раз (с дефисами) или /cancel."
            )
            return
        await state.clear()
        await message.answer(account_ok(me))

    @router.message(Login.password)
    async def got_password(message: Message, state: FSMContext, bot: Bot) -> None:
        try:
            me = await accounts.submit_password(message.from_user.id, message.text or "")
        except Exception as e:  # noqa: BLE001
            await message.answer(f"❌ Пароль не подошёл: <code>{html.escape(str(e))}</code>\nПришли ещё раз или /cancel.")
            return
        await state.clear()
        try:  # удалим сообщение с паролем из чата
            await bot.delete_message(message.chat.id, message.message_id)
        except Exception:  # noqa: BLE001
            pass
        await message.answer(account_ok(me))

    @router.callback_query(F.data == "check")
    async def check(cb: CallbackQuery) -> None:
        row = storage.db.execute(
            "SELECT 1 FROM connections WHERE owner_id = ? AND enabled = 1", (cb.from_user.id,)
        ).fetchone()
        if row:
            await cb.answer("✅ Всё ок, бот подключён и работает!", show_alert=True)
        else:
            await cb.answer(
                "❌ Бот ещё не подключён. Настройки → Изменить профиль → Автоматизация чатов.", show_alert=True
            )

    # ---- подключение / отключение в «Автоматизации чатов»
    @router.business_connection()
    async def on_connection(conn: BusinessConnection, bot: Bot) -> None:
        storage.save_connection(conn.id, conn.user_chat_id, conn.is_enabled)
        log.info("Business connection %s user=%s enabled=%s", conn.id, conn.user.id, conn.is_enabled)
        try:
            if conn.is_enabled:
                await bot.send_message(
                    conn.user_chat_id,
                    "✅ <b>Всё ок! Бот подключён.</b>\n\n"
                    "Теперь я слежу за твоими чатами и сообщу, если кто-то изменит или удалит "
                    "сообщение. Чтобы сохранить фото/видео с таймером — ответь на него любым сообщением.",
                )
            else:
                await bot.send_message(conn.user_chat_id, "🔌 Бот отключён от твоего аккаунта.")
        except Exception as e:  # noqa: BLE001
            # если пользователь ни разу не писал боту — написать ему нельзя
            log.warning("Не могу написать владельцу %s: %s", conn.user_chat_id, e)

    # ---- новое сообщение в чате владельца
    @router.business_message()
    async def on_message(message: Message, bot: Bot) -> None:
        cid = message.business_connection_id
        owner = await resolve_owner(bot, storage, cid)
        if not owner:
            return

        from_owner = message.from_user and message.from_user.id == owner
        if not from_owner:
            storage.save_message(cid, message)
            kind, file_id = extract_media(message)
            if file_id:
                log.info("Медиа %s type_id=%s от %s", kind, file_type_id(file_id), message.chat.id)
            # фото/видео с таймером или «на 1 просмотр» — сохраняем сразу
            if is_self_destructing(file_id):
                await deliver_timed(bot, storage, owner, cid, message)
            return

        # Запасной вариант: владелец ответил на медиа собеседника
        reply = message.reply_to_message
        if reply and reply.from_user and reply.from_user.id != owner:
            kind, _ = extract_media(reply)
            if kind in ("photo", "video", "video_note", "voice"):
                await deliver_timed(bot, storage, owner, cid, reply)

    # ---- сообщение изменено
    @router.edited_business_message()
    async def on_edit(message: Message, bot: Bot) -> None:
        cid = message.business_connection_id
        owner = await resolve_owner(bot, storage, cid)
        if not owner or (message.from_user and message.from_user.id == owner):
            return

        old = storage.get_message(cid, message.chat.id, message.message_id)
        new_text = message.text or message.caption
        old_text = old["text"] if old else None
        storage.save_message(cid, message)

        if old and old_text == new_text and old["file_id"] == extract_media(message)[1]:
            return  # ничего видимого не поменялось (например, реакция)

        text = (
            f"✏️ <b>Сообщение изменено</b>\n"
            f"👤 {who(user_name(message), message.from_user.id if message.from_user else None)}\n\n"
            f"<b>Было:</b>\n{quote(old_text) if old else '<i>(не сохранено — пришло до подключения бота)</i>'}\n"
            f"<b>Стало:</b>\n{quote(new_text)}"
        )
        await bot.send_message(owner, text)

        # если поменяли медиа — пришлём старое
        if old and old["file_id"] and old["file_id"] != extract_media(message)[1]:
            await send_media(bot, owner, old["media_kind"], old["file_id"], "☝️ Медиа до изменения")

    # ---- сообщения удалены
    @router.deleted_business_messages()
    async def on_delete(event: BusinessMessagesDeleted, bot: Bot) -> None:
        cid = event.business_connection_id
        owner = await resolve_owner(bot, storage, cid)
        if not owner:
            return

        unknown = 0
        for mid in event.message_ids:
            old = storage.get_message(cid, event.chat.id, mid)
            if not old:
                unknown += 1
                continue
            if old["from_id"] == owner:
                continue
            header = f"🗑 <b>Сообщение удалено</b>\n👤 {who(old['from_name'], old['from_id'])}\n"
            if old["file_id"]:
                caption = header + f"{MEDIA_NAMES.get(old['media_kind'], 'медиа')}\n"
                if old["text"]:
                    caption += quote(old["text"])
                await send_media(bot, owner, old["media_kind"], old["file_id"], caption[:1024])
            else:
                await bot.send_message(owner, header + "\n" + quote(old["text"]))
            storage.delete_message(cid, event.chat.id, mid)

        if unknown:
            await bot.send_message(
                owner,
                f"🗑 В чате с {html.escape(event.chat.full_name or 'собеседником')} удалено "
                f"{unknown} сообщ. которых нет в базе (отправлены до подключения бота).",
            )

    return router


# ---------------------------------------------------------------- main
async def cleanup_loop(storage: Storage) -> None:
    while True:
        storage.cleanup()
        await asyncio.sleep(6 * 3600)


async def main() -> None:
    load_env(BASE_DIR / ".env")
    token = os.getenv("BOT_TOKEN")
    if not token:
        raise SystemExit("Укажи BOT_TOKEN в .env или переменной окружения")

    import account  # импорт здесь: bot уже полностью загружен (нет циклической зависимости)

    storage = Storage(DB_PATH)
    bot = Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    accounts = account.AccountManager(storage, bot)
    dp = Dispatcher()
    dp.include_router(build_router(storage, accounts))

    asyncio.create_task(cleanup_loop(storage))
    await accounts.start_saved()  # поднять ранее подключённые аккаунты
    me = await bot.get_me()
    log.info("Бот @%s запущен", me.username)
    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        for owner in list(accounts.clients):
            await accounts.stop(owner)


if __name__ == "__main__":
    asyncio.run(main())
