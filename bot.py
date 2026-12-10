"""
Бот для отписей команд.

Переменные окружения (Render -> Environment):
  BOT_TOKEN          - токен бота
  OWNER_ID           - Telegram ID владельца (назначает админов)
  POSTS_CHAT_ID      - группа, куда бот публикует «Приглашение на отписи»
  REVIEW_CHAT_ID     - группа с карточками проверки (отпись / VIP-код); обязательна для проверки отписей
  TECH_LOSS_CHAT_ID  - куда бот пишет автоматический счёт 3:0 / 3:3 за неотпись
  RESULTS_CHAT_ID    - (необязательно) куда приходят результаты от игроков; если не задан - REVIEW_CHAT_ID
  (необязательно) TIMEZONE, REPORT_USER, GIST_ID, GIST_TOKEN, PORT

Возможности:
- Админы создают матчи (команды, 🔑 кто делает приват, время, за сколько минут публиковать приглашение).
- Игроки отписываются за команду (один человек на команду), админы проверяют отписи.
- Игрок команды с 🔑 присылает VIP-код боту, бот пересылает его сопернику; есть «Передать хост».
- Кнопка «Отправить результат» (для всех): игрок присылает 1-2 скриншота с подписью; в чате результатов появляется
  карточка «Принять / Отклонить / Бан» (при отклонении админ пишет причину, она уходит игроку).
- Кнопка «Как пользоваться ботом?» - инструкция для всех пользователей.
- Не отписались за отведённое время - автоматический счёт 3:0 (или 3:3).
"""
import asyncio
import copy
import html
import json
import logging
import os
import re
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup, InputMediaPhoto, ReplyParameters, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, ChatMigrated
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
log = logging.getLogger("signup-bot")



def _env_clean(name: str) -> str:
    return (os.getenv(name) or "").strip().strip("\"'").strip()


def _parse_chat(name: str):
    """ID чата из переменной окружения: -100123… (число) или @username канала."""
    raw = _env_clean(name)
    if not raw:
        return None
    if raw.startswith("@"):
        return raw
    try:
        return int(raw)
    except ValueError:
        log.error("%s=%r - это не числовой ID и не @username, переменная проигнорирована", name, raw)
        return None


def _parse_int(name: str) -> int:
    raw = _env_clean(name)
    try:
        return int(raw) if raw else 0
    except ValueError:
        log.error("%s=%r - должно быть числом", name, raw)
        return 0


BOT_TOKEN = _env_clean("BOT_TOKEN")
OWNER_ID = _parse_int("OWNER_ID")
POSTS_CHAT_ID = _parse_chat("POSTS_CHAT_ID")
REVIEW_CHAT_ID = _parse_chat("REVIEW_CHAT_ID")
TECH_LOSS_CHAT_ID = _parse_chat("TECH_LOSS_CHAT_ID")
RESULTS_CHAT_ID = _parse_chat("RESULTS_CHAT_ID")
TZ_NAME = os.getenv("TIMEZONE", "Europe/Moscow")
try:
    TZ = ZoneInfo(TZ_NAME)
except Exception:  # нет базы tzdata (Windows: pip install tzdata) или неверное имя пояса
    log.error("Часовой пояс %r недоступен, использую UTC+3", TZ_NAME)
    TZ = timezone(timedelta(hours=3))
REPORT_DEFAULT = os.getenv("REPORT_USER", "@HEronesOtpis_bot")  # куда отписываться
GIST_ID = os.getenv("GIST_ID", "")
GIST_TOKEN = os.getenv("GIST_TOKEN", "")
# Файл данных (слоты команд, матчи, отписчики) хранится рядом с bot.py и не зависит от папки,
# из которой запущен бот. Если data.json уже лежит в текущей папке запуска — берётся он.
_HERE = os.path.dirname(os.path.abspath(__file__))
_CANDIDATES = [os.path.join(_HERE, "data.json"), os.path.abspath("data.json")]
DATA_FILE = next((c for c in _CANDIDATES if os.path.exists(c)), _CANDIDATES[0])
HTML = ParseMode.HTML

# ───────────────────────── хранилище ─────────────────────────

DEFAULT_DB = {
    "admins": [],
    "users": {},
    "matches": [],
    "next_id": 1,
    "report_user": None,
    "teams": [],
    "slot_count": 8,
    "banned": [],
    "rosters": {},  # название команды (lower) -> [telegram id игроков]
    "await_vip": {},  # telegram id (строкой) -> id матча, по которому бот ждёт VIP-код
    "results": {},  # id результата (строкой) -> {uid, st: pending/ok/rej/ban}: результаты игроков на проверке
    "next_res": 1,
    "panels": {},  # "chat_id:message_id" -> id админа, открывшего панель в группе (нажимать может только он)
    "saved_at": 0.0,  # время последнего сохранения: по нему выбирается более свежая копия (Gist / файл)
}
db = copy.deepcopy(DEFAULT_DB)
_lock = threading.Lock()


_gist_synced = True  # False - Gist настроен, но данные не удалось получить: пустую базу в Gist не пишем
_push_cv = threading.Condition()
_push_payload = None


def gist_pull(attempts: int = 3):
    """Данные из Gist. None - ошибка/нет настроек, {} - Gist пуст, иначе словарь данных."""
    if not (GIST_ID and GIST_TOKEN):
        return None
    for attempt in range(attempts):
        try:
            req = urllib.request.Request(
                f"https://api.github.com/gists/{GIST_ID}",
                headers={
                    "Authorization": f"Bearer {GIST_TOKEN}",
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "signup-bot",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as r:
                files = json.load(r)["files"]
            content = files.get("data.json", {}).get("content")
            return json.loads(content) if content else {}
        except Exception:
            log.exception("Не удалось загрузить данные из Gist (попытка %s/%s)", attempt + 1, attempts)
            if attempt < attempts - 1:
                time.sleep(2)
    return None


def gist_push(payload: str):
    for attempt in range(3):
        try:
            body = json.dumps({"files": {"data.json": {"content": payload}}}).encode()
            req = urllib.request.Request(
                f"https://api.github.com/gists/{GIST_ID}",
                data=body,
                method="PATCH",
                headers={
                    "Authorization": f"Bearer {GIST_TOKEN}",
                    "Accept": "application/vnd.github+json",
                    "Content-Type": "application/json",
                    "User-Agent": "signup-bot",
                },
            )
            urllib.request.urlopen(req, timeout=15).close()
            return
        except Exception:
            log.exception("Не удалось сохранить данные в Gist (попытка %s/3)", attempt + 1)
            time.sleep(2)


def _gist_worker():
    """Один поток-писатель: всегда отправляет самую свежую версию, старые не перезатирают новые."""
    global _push_payload
    while True:
        with _push_cv:
            while _push_payload is None:
                _push_cv.wait()
            payload, _push_payload = _push_payload, None
        gist_push(payload)


def gist_enqueue(payload: str):
    global _push_payload
    with _push_cv:
        _push_payload = payload
        _push_cv.notify()


def _stamp(d) -> float:
    try:
        return float((d or {}).get("saved_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def normalize():
    """Приводит данные к ожидаемому виду (на случай старого/повреждённого data.json)."""
    for key, default in DEFAULT_DB.items():
        val = db.get(key)
        if key == "report_user":  # None или строка (раньше строка сбрасывалась в None при каждом запуске)
            if val is not None and not isinstance(val, str):
                db[key] = None
        elif key == "saved_at":
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                db[key] = 0.0
        elif isinstance(val, bool) or not isinstance(val, type(default)):
            db[key] = copy.deepcopy(default)
    db["admins"] = [int(x) for x in db["admins"] if str(x).lstrip("-").isdigit()]
    db["banned"] = [int(x) for x in db["banned"] if str(x).lstrip("-").isdigit()]
    db["teams"] = [str(t) if t else "" for t in db["teams"]]
    db["users"] = {str(k): v for k, v in db["users"].items() if isinstance(v, dict)}
    rosters = {}
    for t, ids in db["rosters"].items():
        if isinstance(ids, list):
            rosters[str(t).lower()] = [int(i) for i in ids if str(i).lstrip("-").isdigit()]
    db["rosters"] = rosters
    db["matches"] = [m for m in db["matches"] if isinstance(m, dict) and str(m.get("id")).isdigit()]
    for m in db["matches"]:
        m["id"] = int(m["id"])
        if not isinstance(m.get("signed"), list):
            m["signed"] = []
        if not isinstance(m.get("signers"), dict):
            m["signers"] = {}
        m["signers"] = {str(k): v for k, v in m["signers"].items()}
        m["signed"] = [int(i) for i in m["signed"] if str(i).isdigit()]
        if "confirmed" in m:
            conf = m["confirmed"] if isinstance(m["confirmed"], list) else []
            m["confirmed"] = [int(i) for i in conf if str(i).isdigit()]
    top = max((m["id"] for m in db["matches"]), default=0)
    db["next_id"] = max(int(db["next_id"] or 1), top + 1)  # id матчей не должны повторяться


def _read_local():
    if not os.path.exists(DATA_FILE):
        return None
    try:
        with open(DATA_FILE, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        log.exception("Не удалось прочитать %s", DATA_FILE)
        return None


def load():
    global db, _gist_synced
    gist = gist_pull()
    gist_failed = bool(GIST_ID and GIST_TOKEN) and gist is None
    local = _read_local()
    data = gist if isinstance(gist, dict) and gist else None
    if local and (not data or _stamp(local) > _stamp(data)):
        if data:
            log.warning("Локальный файл свежее Gist - беру локальные данные")
        data = local
    if gist_failed:
        # Gist недоступен: работаем с тем, что есть, но в Gist не пишем, пока его не удастся прочитать
        _gist_synced = False
        log.error("Gist недоступен: запись в Gist отключена, пока данные оттуда не загрузятся")
    db = {**copy.deepcopy(DEFAULT_DB), **(data or {})}
    normalize()
    if len(db.get("teams") or []) > int(db.get("slot_count") or 0):
        db["slot_count"] = min(MAX_SLOTS, len(db["teams"]))
    fit_slots()


def save():
    with _lock:
        db["saved_at"] = time.time()
        payload = json.dumps(db, ensure_ascii=False, indent=1)
        try:
            tmp = DATA_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, DATA_FILE)  # атомарно: файл не повредится при сбое посреди записи
        except Exception:
            log.exception("Не удалось записать %s", DATA_FILE)
    if GIST_ID and GIST_TOKEN and _gist_synced:
        gist_enqueue(payload)


# ───────────────────────── утилиты ─────────────────────────

MAX_SLOTS = 40


def fit_slots():
    """Приводит список команд-слотов к заданному количеству слотов."""
    n = max(2, min(MAX_SLOTS, int(db.get("slot_count") or 8)))
    t = [x or "" for x in db.get("teams", [])]
    db["slot_count"] = n
    db["teams"] = (t + [""] * n)[:n]


def is_banned(uid: int) -> bool:
    return uid in db.get("banned", [])


def user_label(uid: int) -> str:
    u = db["users"].get(str(uid), {})
    s = esc(u.get("name") or uid)
    if u.get("username"):
        s += f" (@{esc(u['username'])})"
    return s


def filled_teams() -> list:
    return [t for t in db["teams"] if t]



async def safe_answer(q, *args, **kwargs):
    """q.answer(), который не роняет обработчик (старая кнопка, повторный ответ и т.п.)."""
    try:
        await q.answer(*args, **kwargs)
    except Exception as e:
        log.debug("callback answer: %s", e)


def clip(text: str, limit: int = 4000) -> str:
    """Обрезает слишком длинный текст по границе абзаца (лимит Telegram - 4096)."""
    if len(text) <= limit:
        return text
    cut = text.rfind("\n\n", 0, limit - 20)
    if cut < limit // 2:
        cut = text.rfind("\n", 0, limit - 20)
    if cut < 0:
        cut = limit - 20
    return text[:cut] + "\n\n…"


def esc(s) -> str:
    return html.escape(str(s))


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def from_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


def fmt(s: str) -> str:
    return from_iso(s).astimezone(TZ).strftime("%d.%m %H:%M")


def is_owner(uid: int) -> bool:
    return uid == OWNER_ID


def is_admin(uid: int) -> bool:
    return is_owner(uid) or uid in db["admins"]


def posts_chat():
    """Группа для приглашений на отписи (POSTS_CHAT_ID)."""
    return POSTS_CHAT_ID


def tech_chat():
    """Куда писать автоматический счёт (TECH_LOSS_CHAT_ID); если не задан - в чат постов."""
    return TECH_LOSS_CHAT_ID or POSTS_CHAT_ID


def review_chat():
    """Группа для карточек проверки (REVIEW_CHAT_ID)."""
    return REVIEW_CHAT_ID


def results_chat():
    """Куда приходят результаты от игроков (RESULTS_CHAT_ID, иначе группа проверки)."""
    return RESULTS_CHAT_ID or REVIEW_CHAT_ID


def fmt_chat(v) -> str:
    return f"<code>{esc(v)}</code>" if v else "не задан"


def parse_when(text: str):
    """'21:30' (сегодня/завтра), '05.12 21:30' или '05.12.2026 21:30' -> datetime в TZ или None."""
    t = text.strip()
    now = datetime.now(TZ)
    try:
        m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", t)
        if m:
            dt = now.replace(hour=int(m[1]), minute=int(m[2]), second=0, microsecond=0)
            return dt if dt > now else dt + timedelta(days=1)
        m = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}|\d{2}))?\s+(\d{1,2})[:.](\d{2})", t)
        if m:
            y = int(m[3]) if m[3] else now.year
            if y < 100:
                y += 2000
            dt = datetime(y, int(m[2]), int(m[1]), int(m[4]), int(m[5]), tzinfo=TZ)
            if not m[3] and dt < now - timedelta(days=60):
                dt = dt.replace(year=y + 1)  # «05.01» в декабре - это январь следующего года
            return dt
    except ValueError:
        return None
    return None


def m_teams(m: dict) -> list:
    """Команды матча (поддерживает и старый формат t1/t2)."""
    return m.get("teams") or [m["t1"], m["t2"]]


def confirmed_list(m: dict) -> list:
    """Команды, отпись которых подтвердил админ (для старых матчей без поля - как signed)."""
    return m["confirmed"] if "confirmed" in m else m.get("signed", [])


def invite_text(m: dict, bot_username: str) -> str:
    target = db.get("report_user") or REPORT_DEFAULT
    lines = []
    for i, t in enumerate(m_teams(m), 1):
        key = " 🔑" if m.get("key") == i else ""
        mark = "✅" if i in confirmed_list(m) else "❌"
        lines.append(f"{esc(t)} - {mark}{key}")
    return (
        "<b>Приглашение на отписи</b>\n\n"
        + "\n\n".join(lines)
        + "\n\n🔑 — команда создаёт приватный сервер\n\n"
        + f"{esc(target)} куда отписываться"
    )


def user_clubs(uid: int) -> set:
    """Клубы (в нижнем регистре), в составе которых числится игрок.
    ЕДИНСТВЕННОЕ место, которое нужно заменить, если состав берётся из @TransferMarketSLSBot."""
    return {t for t, ids in db.get("rosters", {}).items() if uid in ids}


def match_line(m: dict) -> str:
    if m["posted"] is True:
        st = "✅ опубликовано"
    elif m["posted"] == "skipped":
        st = "⏭ пропущено"
    else:
        st = "⏳ ждёт"
    teams = m_teams(m)
    k = m.get("key") or 0
    key_s = f"\n🔑 приват: {esc(teams[k - 1])}" if 1 <= k <= len(teams) else ""
    names = " 🆚 ".join(f"<b>{esc(t)}</b>" for t in teams)
    return (
        f"#{m['id']} {names}{key_s}\n"
        f"🕒 матч {fmt(m['start'])}, приглашение {fmt(m['publish_at'])} — {st}\n"
        f"⏱ время на отпись: {m.get('wait', 15)} мин"
    )


def touch(update: Update):
    u = update.effective_user
    if not u:
        return
    rec = {"name": u.full_name, "username": u.username}
    if db["users"].get(str(u.id)) != rec:
        db["users"][str(u.id)] = rec
        save()


def resolve_user(arg: str):
    arg = arg.strip()
    if re.fullmatch(r"\d+", arg):
        return int(arg)
    uname = arg.lstrip("@").lower()
    for uid, u in db["users"].items():
        if (u.get("username") or "").lower() == uname:
            return int(uid)
    return None


def main_menu(uid: int) -> InlineKeyboardMarkup:
    rows = [
        [Btn("✍️ Отписаться", callback_data="signmenu")],
        [Btn("📊 Отправить результат", callback_data="res")],
        [Btn("❓ Как пользоваться ботом?", callback_data="help")],
    ]
    if is_admin(uid):
        rows += [
            [Btn("➕ Создать матч", callback_data="new")],
            [Btn("📋 Матчи", callback_data="list")],
            [Btn("🏷 Команды", callback_data="teams")],
            [Btn("🚫 Блокировки", callback_data="bans")],
            [Btn("⚙️ Настройки", callback_data="settings")],
        ]
    if is_owner(uid):
        rows.append([Btn("👑 Админы", callback_data="admins")])
    return InlineKeyboardMarkup(rows)


BACK_KB = InlineKeyboardMarkup([[Btn("⬅️ Меню", callback_data="menu")]])
CANCEL_KB = InlineKeyboardMarkup([[Btn("✖️ Отмена", callback_data="cancel")]])


async def show(update: Update, text: str, kb=None):
    text = clip(text)
    q = update.callback_query
    if q:
        try:
            await q.edit_message_text(text, reply_markup=kb, parse_mode=HTML)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
            log.exception("show(): не удалось обновить сообщение")
        except Exception:
            log.exception("show(): ошибка при обновлении сообщения")
        plain = html.unescape(re.sub(r"<[^>]+>", "", text))
        for kwargs in ({"parse_mode": HTML}, {}):
            try:
                if not q.message:  # сообщение с кнопкой недоступно - пишем в личку игроку
                    await q.get_bot().send_message(q.from_user.id, text if kwargs else plain, reply_markup=kb, **kwargs)
                    return
                await q.message.reply_text(text if kwargs else plain, reply_markup=kb, **kwargs)
                return
            except Exception:
                log.exception("show(): не удалось отправить новым сообщением")
    else:
        try:
            await update.effective_message.reply_text(text, reply_markup=kb, parse_mode=HTML)
        except BadRequest:
            log.exception("show(): HTML не принят, отправляю простым текстом")
            plain = html.unescape(re.sub(r"<[^>]+>", "", text))
            await update.effective_message.reply_text(plain, reply_markup=kb)


async def send_new(update: Update, ctx: ContextTypes.DEFAULT_TYPE, text: str, kb=None):
    sent = await ctx.bot.send_message(update.effective_chat.id, text, reply_markup=kb, parse_mode=HTML)
    if sent.chat.type != "private" and update.effective_user:
        register_panel(sent, update.effective_user.id)


def register_panel(msg, uid: int):
    """Запоминает, кто открыл панель в группе: кнопки под ней доступны только ему."""
    panels = db.setdefault("panels", {})
    panels[f"{msg.chat_id}:{msg.message_id}"] = uid
    while len(panels) > 300:
        panels.pop(next(iter(panels)))
    save()


async def panel_gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """В группах кнопки панели нажимает только тот, кто её открыл (/start)."""
    q = update.callback_query
    msg = q.message
    if not msg or msg.chat.type == "private":
        return
    owner = db.get("panels", {}).get(f"{msg.chat_id}:{msg.message_id}")
    if owner is not None and q.from_user.id != owner:
        await safe_answer(q, "Эта панель открыта другим админом. Напишите /start, чтобы открыть свою.", show_alert=True)
        raise ApplicationHandlerStop


# ───────────────────────── меню ─────────────────────────


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    chat = update.effective_chat
    if chat.type != "private":
        # В группах /start отвечает только админам бота (владелец + назначенные); остальных игнорируем молча.
        user = update.effective_user
        if chat.type in ("group", "supergroup") and user and is_admin(user.id):
            touch(update)
            role = "👑 владелец" if is_owner(user.id) else "🛠 админ"
            sent = await update.effective_message.reply_text(
                f"Панель бота. Открыл: {esc(user.full_name)} ({role})\n"
                "Кнопки доступны только ему.\n\nВыберите действие:",
                reply_markup=main_menu(user.id),
                parse_mode=HTML,
            )
            register_panel(sent, user.id)
        return
    touch(update)
    if ctx.args and ctx.args[0].startswith("sign_") and ctx.args[0][5:].isdigit():
        await handle_sign(update, ctx, int(ctx.args[0][5:]))
        return
    uid = update.effective_user.id
    role = "👑 владелец" if is_owner(uid) else ("🛠 админ" if is_admin(uid) else "игрок")
    await update.message.reply_text(
        f"Привет! Я бот для отписей команд.\nВаша роль: {role}\n\n"
        "Не знаете, с чего начать? Нажмите «❓ Как пользоваться ботом?».\n\nВыберите действие:",
        reply_markup=main_menu(uid),
    )


def help_text(uid: int) -> str:
    text = (
        "❓ <b>Как пользоваться ботом</b>\n\n"
        "<b>1. Отпись на матч</b>\n"
        "Когда в группе появится сообщение «Приглашение на отписи», нажмите под ним «✍️ Отписаться» "
        "(или кнопку «✍️ Отписаться» в меню бота). Выберите свою команду. "
        "За каждую команду отписывается только один человек, после одобрения отписи админом у команды появится ✅.\n"
        "⚠️ Успейте в отведённое время: если команда не отпишется, бот сам напишет в канал "
        "техническое поражение 0:3 (если не отписались обе команды — 3:3).\n\n"
        "<b>2. Проверка отписи</b>\n"
        "Админы проверяют каждую отпись. Если отпись отклонят, бот пришлёт причину, "
        "и вы сможете отписаться снова.\n\n"
        "<b>3. Приватный сервер 🔑</b>\n"
        "• Если 🔑 у вашей команды — после одобрения отписи бот попросит VIP-код. Создайте приват, "
        "отправьте код сообщением в бот и нажмите «✅ Отправить» — бот перешлёт его сопернику. "
        "Не получается создать сервер? Нажмите «🔁 Передать хост» — запрос уйдёт сопернику (всего 2 попытки).\n"
        "• Если 🔑 у соперника — VIP-код придёт вам от бота в личные сообщения. Под кодом две кнопки: "
        "«🔁 Сменить VIP-код» — вы создаёте свой сервер и присылаете свой код (он уйдёт сопернику после проверки админами), "
        "«❌ Неправильный VIP-код» — жалоба админам; если её примут, соперник пришлёт код заново.\n\n"
        "<b>4. Результат матча 📊</b>\n"
        "Нажмите «📊 Отправить результат», пришлите 1–2 скриншота результата и добавьте подпись "
        "(команды и счёт). Подпись можно написать прямо к фото или отдельным сообщением. "
        "Затем нажмите «✅ Отправить» — результат уйдёт админам на проверку, а ответ придёт вам в личку.\n\n"
        "<b>Важно</b>\n"
        "• Обязательно нажмите /start в этом боте — иначе он не сможет написать вам в личку "
        "(VIP-код, ответ админа).\n"
        "• За нарушения админ может заблокировать пользователя."
    )
    if is_admin(uid):
        text += (
            "\n\n🛠 <b>Для админов</b>\n"
            "• «➕ Создать матч» — выберите команды, кто делает 🔑, время матча, за сколько минут "
            "публиковать приглашение и сколько минут давать на отпись. Бот опубликует приглашение сам.\n"
            "• «🏷 Команды» — слоты команд для быстрого выбора. «📋 Матчи» — список, публикация сразу, удаление.\n"
            "• Карточки «Принять / Отклонить / Бан» приходят в группу проверки. "
            "При отклонении ответьте реплаем с причиной.\n"
            "• Новый VIP-код и жалобы на неправильный VIP-код тоже приходят карточками с кнопками. "
            "«Принять» на жалобе — хост должен прислать код заново.\n"
            "• Результаты игроков приходят в чат результатов с теми же кнопками. В канале причину отклонения "
            "пишите боту в личку (нужно один раз нажать /start).\n"
            "• «⚙️ Настройки» — чаты и проверка доступа бота к ним (или /chats).\n"
            "• /ban, /unban, /banned, /setuser @username, /addplayer, /delplayer, /roster."
        )
    if is_owner(uid):
        text += "\n• 👑 Владелец: /addadmin, /deladmin, /admins."
    return text


async def cmd_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Показывает ID чата - для переменных POSTS_CHAT_ID и т.п. Работает в любом чате."""
    chat = update.effective_chat
    title = esc(chat.title or chat.full_name or "")
    await update.effective_message.reply_text(
        f"ID этого чата: <code>{chat.id}</code>\nТип: {esc(chat.type)}" + (f"\nНазвание: {title}" if title else "")
        + f"\nВаш ID: <code>{update.effective_user.id}</code>",
        parse_mode=HTML,
    )


async def cmd_id_channel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/id, написанное в канале (бот должен быть админом канала): бот отвечает ID канала."""
    post = update.channel_post
    if not post:
        return
    chat = post.chat
    try:
        await ctx.bot.send_message(
            chat.id,
            f"ID этого канала: <code>{chat.id}</code>\nНазвание: {esc(chat.title or '')}\n\n"
            "Впишите ID в переменную Render. Это сообщение и команду /id можно удалить.",
            parse_mode=HTML,
        )
    except Exception:
        log.exception("Не удалось ответить на /id в канале")


async def on_forwarded_id(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Пересланный в личку боту пост из канала/группы: показывает ID источника (для админов)."""
    msg = update.message
    if not msg or not is_admin(update.effective_user.id) or res_active(ctx):
        return  # во время отправки результата пересланные скриншоты не трогаем
    origin = getattr(msg, "forward_origin", None)
    chat = getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
    if not chat:
        return
    title = esc(chat.title or chat.username or "")
    await msg.reply_text(
        f"ID чата: <code>{chat.id}</code>\nТип: {esc(chat.type)}" + (f"\nНазвание: {title}" if title else "")
        + (f"\nЮзернейм: @{esc(chat.username)}" if chat.username else ""),
        parse_mode=HTML,
    )
    raise ApplicationHandlerStop


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        return
    touch(update)
    await update.message.reply_text(help_text(update.effective_user.id), parse_mode=HTML, reply_markup=BACK_KB)


async def check_chats(bot) -> str:
    """Проверяет, что бот видит все настроенные чаты и может в них писать."""
    me = await bot.get_me()
    items = [
        ("POSTS_CHAT_ID (приглашения)", POSTS_CHAT_ID),
        ("REVIEW_CHAT_ID (проверка)", REVIEW_CHAT_ID),
        ("TECH_LOSS_CHAT_ID (авто-счёт)", TECH_LOSS_CHAT_ID),
        ("RESULTS_CHAT_ID (результаты игроков)", RESULTS_CHAT_ID),
    ]
    lines = []
    for label, cid in items:
        if not cid:
            lines.append(f"➖ {label}: не задан")
            continue
        try:
            chat = await bot.get_chat(cid)
            member = await bot.get_chat_member(chat.id, me.id)
            st = member.status
            title = esc(chat.title or chat.username or cid)
            if st in ("left", "kicked"):
                lines.append(f"❌ {label}: бот не состоит в «{title}»")
            elif chat.type == "channel" and not (st == "creator" or getattr(member, "can_post_messages", False)):
                lines.append(f"❌ {label}: в канале «{title}» боту нужны права админа на публикацию")
            elif st == "restricted" and not getattr(member, "can_send_messages", True):
                lines.append(f"❌ {label}: в «{title}» боту запрещено писать")
            else:
                lines.append(f"✅ {label}: «{title}» ({esc(chat.type)}, <code>{esc(chat.id)}</code>)")
        except ChatMigrated as e:
            lines.append(
                f"❌ {label}: группа стала супергруппой, ID изменился. Новый ID: <code>{esc(e.new_chat_id)}</code> — "
                "впишите его в переменную."
            )
        except Exception as e:
            hint = ""
            if "not found" in str(e).lower():
                hint = (
                    "\n    Бот не видит этот чат: добавьте его в группу (или проверьте, что в Render указан токен именно этого бота) "
                    "и отправьте в группе /id@" + str(me.username)
                )
            lines.append(f"❌ {label}: <code>{esc(cid)}</code> — {esc(type(e).__name__)}: {esc(e)}{hint}")
    return "\n".join(lines)


CHK_KB = InlineKeyboardMarkup(
    [[Btn("🔄 Проверить снова", callback_data="chk")], [Btn("⬅️ Меню", callback_data="menu")]]
)


async def cmd_chats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id) or update.effective_chat.type != "private":
        return
    report = await check_chats(ctx.bot)
    await update.message.reply_text("🩺 <b>Проверка чатов</b>\n\n" + report, parse_mode=HTML, reply_markup=CHK_KB)


async def show_matches(update: Update):
    if not db["matches"]:
        await show(update, "Матчей пока нет.", BACK_KB)
        return
    ms = sorted(db["matches"], key=lambda m: m.get("start", ""))
    text = "📋 <b>Матчи</b>\n\n" + "\n\n".join(match_line(m) for m in ms)
    rows = [
        [Btn(f"📣 #{m['id']} сейчас", callback_data=f"pub:{m['id']}"), Btn(f"🗑 #{m['id']}", callback_data=f"del:{m['id']}")]
        for m in ms
    ][:98]
    rows.append([Btn("⬅️ Меню", callback_data="menu")])
    await show(update, text, InlineKeyboardMarkup(rows))


async def on_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    d = q.data
    if not d.startswith("pub:"):
        await safe_answer(q)
    uid = q.from_user.id

    if d == "menu":
        ctx.user_data.clear()
        await show(update, "Выберите действие:", main_menu(uid))

    elif d == "list":
        if not is_admin(uid):
            return
        await show_matches(update)

    elif d.startswith("del:"):
        if not is_admin(uid):
            return
        mid = int(d[4:])
        m = find_match(mid)
        if m:
            db["matches"] = [x for x in db["matches"] if x["id"] != mid]
            for k in [k for k, v in db["await_vip"].items() if v == mid]:
                db["await_vip"].pop(k, None)
            save()
            if m.get("posted") is True and m.get("msg_id") and not m.get("closed"):
                try:  # убираем кнопку у уже опубликованного приглашения
                    await ctx.bot.edit_message_reply_markup(chat_id=m["chat"], message_id=m["msg_id"], reply_markup=None)
                except Exception:
                    log.debug("не удалось убрать кнопку у приглашения #%s", mid)
        await show_matches(update)

    elif d.startswith("pub:"):
        if not is_admin(uid):
            return
        mid = int(d[4:])
        m = find_match(mid)
        if not m:
            return
        if m.get("posted") is True and m.get("msg_id") and not m.get("closed"):
            await safe_answer(q, "Приглашение уже опубликовано. Повторная публикация стёрла бы все отписи.", show_alert=True)
            return
        try:
            await post_invite(ctx, m)
            m["posted"] = True
            save()
            await safe_answer(q, "Опубликовано ✅", show_alert=True)
        except Exception as e:
            await safe_answer(q, f"Не удалось: {e}"[:190], show_alert=True)
        await show_matches(update)

    elif d == "teams":
        if not is_admin(uid):
            return
        await show_teams(update)

    elif d == "bans" or d.startswith("lunban:"):
        if not is_admin(uid):
            return
        if d.startswith("lunban:"):
            bid = int(d[7:])
            if bid in db["banned"]:
                db["banned"].remove(bid)
                save()
        if db["banned"]:
            text = "🚫 <b>Блокировки</b>\n\n" + "\n".join(
                f"• {user_label(b)} — <code>{b}</code>" for b in db["banned"]
            )
            rows = [[Btn(f"✅ Разблокировать {(db['users'].get(str(b), {}).get('name') or b)}"[:60], callback_data=f"lunban:{b}")] for b in db["banned"]]
        else:
            text = "🚫 <b>Блокировки</b>\n\nЗаблокированных нет."
            rows = []
        text += "\n\nБлокировать можно кнопкой «🚫 Бан» на карточке проверки или командой /ban."
        rows.append([Btn("⬅️ Меню", callback_data="menu")])
        await show(update, text, InlineKeyboardMarkup(rows))

    elif d == "help":
        await show(update, help_text(uid), BACK_KB)

    elif d == "settings":
        if not is_admin(uid):
            return
        text = (
            "⚙️ <b>Настройки</b>\n\n"
            "Чаты задаются переменными окружения (Render → Environment):\n"
            f"• POSTS_CHAT_ID (приглашения): {fmt_chat(POSTS_CHAT_ID)}\n"
            f"• REVIEW_CHAT_ID (проверка): {fmt_chat(REVIEW_CHAT_ID)}\n"
            f"• TECH_LOSS_CHAT_ID (авто-счёт): {fmt_chat(TECH_LOSS_CHAT_ID)}\n"
            f"• RESULTS_CHAT_ID (результаты игроков; если не задан — REVIEW_CHAT_ID): {fmt_chat(RESULTS_CHAT_ID)}\n\n"
            f"Куда отписываться: {esc(db.get('report_user') or REPORT_DEFAULT)}\n"
            f"Часовой пояс: {esc(TZ_NAME)}\n\n"
            "• <code>/setuser @username</code> — какой юз писать в приглашении "
            "(<code>/setuser -</code> вернуть значение по умолчанию).\n"
            "• Бот должен быть добавлен в каждый чат (в канале — админом с правом публикации). "
            "Нажмите «🩺 Проверить чаты», чтобы убедиться, что всё работает."
        )
        kb = InlineKeyboardMarkup(
            [[Btn("🩺 Проверить чаты", callback_data="chk")], [Btn("⬅️ Меню", callback_data="menu")]]
        )
        await show(update, text, kb)

    elif d == "chk":
        if not is_admin(uid):
            return
        await show(update, "⏳ Проверяю чаты…", None)
        report = await check_chats(ctx.bot)
        await show(update, "🩺 <b>Проверка чатов</b>\n\n" + report, CHK_KB)

    elif d == "admins":
        if not is_owner(uid):
            return
        await show(update, admins_text(), BACK_KB)


TA_NAME, SC_NUM, SL_NAME = 20, 21, 22


async def show_teams(update: Update):
    fit_slots()
    teams = db["teams"]
    lines = "\n".join(f"{i + 1}. {esc(t) if t else '—'}" for i, t in enumerate(teams))
    text = (
        f"🏷 <b>Команды</b>\n\nСлотов: {len(teams)}, заполнено: {len(filled_teams())}\n\n{lines}\n\n"
        "Нажмите на слот, чтобы вписать или заменить команду."
    )
    rows = []
    row = []
    for i, t in enumerate(teams):
        row.append(Btn(f"{i + 1} · {t or 'пусто'}", callback_data=f"slot:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append(
        [Btn("🔢 Кол-во слотов", callback_data="slotcount"), Btn("➕ Списком", callback_data="tadd")]
    )
    rows.append([Btn("⬅️ Меню", callback_data="menu")])
    await show(update, text, InlineKeyboardMarkup(rows))


# --- количество слотов ---


async def sc_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await safe_answer(q, "Нет доступа", show_alert=True)
        return ConversationHandler.END
    await safe_answer(q)
    fit_slots()
    kb = InlineKeyboardMarkup(
        [
            [Btn(str(n), callback_data=f"sc:{n}") for n in (4, 6, 8)],
            [Btn(str(n), callback_data=f"sc:{n}") for n in (10, 12, 16)],
            [Btn(str(n), callback_data=f"sc:{n}") for n in (20, 24, 32)],
            [Btn("✖️ Отмена", callback_data="cancel")],
        ]
    )
    await show(
        update,
        f"Сколько слотов под команды? Сейчас: {db['slot_count']}.\n"
        f"Выберите кнопкой или напишите число от 2 до {MAX_SLOTS}.",
        kb,
    )
    return SC_NUM


async def _set_count(update: Update, ctx: ContextTypes.DEFAULT_TYPE, n: int):
    lost = len([t for t in db["teams"][n:] if t])
    db["slot_count"] = n
    fit_slots()
    save()
    if lost:
        await ctx.bot.send_message(update.effective_chat.id, f"⚠️ Удалено команд из лишних слотов: {lost}")
    await show_teams(update)
    return ConversationHandler.END


async def sc_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    return await _set_count(update, ctx, int(q.data.split(":")[1]))


async def sc_txt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    t = update.message.text.strip()
    if not t.isdigit() or not 2 <= int(t) <= MAX_SLOTS:
        await update.message.reply_text(f"Нужно число от 2 до {MAX_SLOTS}.", reply_markup=CANCEL_KB)
        return SC_NUM
    return await _set_count(update, ctx, int(t))


# --- один слот ---


async def slot_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await safe_answer(q, "Нет доступа", show_alert=True)
        return ConversationHandler.END
    await safe_answer(q)
    fit_slots()
    i = int(q.data.split(":")[1])
    if i >= len(db["teams"]):
        return ConversationHandler.END
    ctx.user_data["slot"] = i
    cur = db["teams"][i]
    rows = []
    if cur:
        rows.append([Btn("🗑 Очистить слот", callback_data="sclr")])
    rows.append([Btn("✖️ Отмена", callback_data="cancel")])
    await show(
        update,
        f"Слот {i + 1}: {esc(cur) if cur else 'пусто'}\n\nНапишите название команды для этого слота.",
        InlineKeyboardMarkup(rows),
    )
    return SL_NAME


async def slot_name(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    i = ctx.user_data.get("slot")
    name = update.message.text.strip()[:40]
    if i is None or not name:
        return SL_NAME
    fit_slots()
    if i >= len(db["teams"]):
        ctx.user_data.pop("slot", None)
        await show_teams(update)
        return ConversationHandler.END
    if any(t.lower() == name.lower() for j, t in enumerate(db["teams"]) if t and j != i):
        await update.message.reply_text("Такая команда уже есть в другом слоте. Напишите другое название.", reply_markup=CANCEL_KB)
        return SL_NAME
    db["teams"][i] = name
    save()
    ctx.user_data.pop("slot", None)
    await show_teams(update)
    return ConversationHandler.END


async def slot_clear(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    i = ctx.user_data.pop("slot", None)
    if i is not None and i < len(db["teams"]):
        db["teams"][i] = ""
        save()
    await show_teams(update)
    return ConversationHandler.END


# --- добавить списком ---


async def tadd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await safe_answer(q, "Нет доступа", show_alert=True)
        return ConversationHandler.END
    await safe_answer(q)
    await show(
        update,
        "Пришлите названия команд, по одной на строку. Они займут свободные слоты по порядку.",
        CANCEL_KB,
    )
    return TA_NAME


async def tadd_names(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    fit_slots()
    existing = {t.lower() for t in db["teams"] if t}
    added = skipped = 0
    for line in update.message.text.splitlines():
        name = line.strip()[:40]
        if not name or name.lower() in existing:
            continue
        if "" not in db["teams"]:
            skipped += 1
            continue
        db["teams"][db["teams"].index("")] = name
        existing.add(name.lower())
        added += 1
    save()
    msg = f"✅ Добавлено: {added}"
    if skipped:
        msg += f"\n⚠️ Не хватило слотов для {skipped} команд. Увеличьте количество слотов."
    await update.message.reply_text(msg)
    await show_teams(update)
    return ConversationHandler.END


def admins_text() -> str:
    lines = []
    for a in db["admins"]:
        u = db["users"].get(str(a), {})
        un = f" @{u['username']}" if u.get("username") else ""
        lines.append(f"• {esc(u.get('name') or '—')}{esc(un)} — <code>{a}</code>")
    body = "\n".join(lines) if lines else "Пока нет."
    return (
        "👑 <b>Админы</b>\n\n" + body + "\n\n"
        "<code>/addadmin 123456789</code> — добавить по ID\n"
        "<code>/addadmin @username</code> — если человек уже нажимал /start в боте\n"
        "Или ответьте командой <code>/addadmin</code> на сообщение человека.\n"
        "<code>/deladmin</code> — убрать (так же).\n"
        "<code>/admins</code> — список."
    )


# ───────────────────────── админы / настройки (команды) ─────────────────────────


def target_from(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    if ctx.args:
        return resolve_user(ctx.args[0])
    if msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        db["users"][str(u.id)] = {"name": u.full_name, "username": u.username}
        return u.id
    return None


async def cmd_addadmin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    uid = target_from(update, ctx)
    if not uid:
        await update.message.reply_text(
            "Не нашёл пользователя. Укажите числовой ID, либо пусть человек нажмёт /start в боте, "
            "либо ответьте командой на его сообщение."
        )
        return
    if uid not in db["admins"] and uid != OWNER_ID:
        db["admins"].append(uid)
    save()
    await update.message.reply_text(f"✅ Админ добавлен: <code>{uid}</code>", parse_mode=HTML)


async def cmd_deladmin(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_owner(update.effective_user.id):
        return
    uid = target_from(update, ctx)
    if not uid or uid not in db["admins"]:
        await update.message.reply_text("Такого админа нет в списке.")
        return
    db["admins"].remove(uid)
    save()
    await update.message.reply_text(f"✅ Админ удалён: <code>{uid}</code>", parse_mode=HTML)


async def cmd_admins(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if update.effective_chat.type != "private":
        await update.message.reply_text("Эта команда работает только в личных сообщениях с ботом.")
        return
    await update.message.reply_text(admins_text(), parse_mode=HTML)


async def cmd_setuser(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not ctx.args:
        cur = db.get("report_user") or REPORT_DEFAULT
        await update.message.reply_text(f"Сейчас в приглашении: {cur}\nЧтобы изменить: /setuser @username")
        return
    val = ctx.args[0]
    if val == "-":
        db["report_user"] = None
    else:
        db["report_user"] = val if val.startswith("@") else "@" + val
    save()
    await update.message.reply_text(f"✅ Теперь в приглашении: {db['report_user'] or REPORT_DEFAULT}")


async def cmd_ban(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    uid = target_from(update, ctx)
    if not uid:
        await update.message.reply_text(
            "Укажите ID или @username (человек должен был нажимать /start в боте), либо ответьте командой на его сообщение."
        )
        return
    if is_admin(uid):
        await update.message.reply_text("Нельзя заблокировать админа.")
        return
    if uid not in db["banned"]:
        db["banned"].append(uid)
    save()
    await update.message.reply_text(f"🚫 Заблокирован: {user_label(uid)}", parse_mode=HTML)


async def cmd_unban(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    uid = target_from(update, ctx)
    if not uid or uid not in db["banned"]:
        await update.message.reply_text("Такого пользователя нет в блокировках.")
        return
    db["banned"].remove(uid)
    save()
    await update.message.reply_text(f"✅ Разблокирован: {user_label(uid)}", parse_mode=HTML)


async def cmd_banned(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    if not db["banned"]:
        await update.message.reply_text("Заблокированных нет.")
        return
    await update.message.reply_text(
        "🚫 <b>Заблокированы:</b>\n" + "\n".join(f"• {user_label(b)} — <code>{b}</code>" for b in db["banned"]),
        parse_mode=HTML,
    )


def _parse_player_args(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """/cmd <id|@user> <команда>  или ответом на сообщение: /cmd <команда>"""
    msg = update.message
    args = list(ctx.args)
    if msg.reply_to_message and msg.reply_to_message.from_user:
        u = msg.reply_to_message.from_user
        db["users"][str(u.id)] = {"name": u.full_name, "username": u.username}
        return u.id, " ".join(args).strip()
    if len(args) < 2:
        return None, ""
    return resolve_user(args[0]), " ".join(args[1:]).strip()


async def cmd_addplayer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    uid, team = _parse_player_args(update, ctx)
    if not uid or not team:
        await update.message.reply_text(
            "Формат: /addplayer 123456789 Барселона\n"
            "или /addplayer @username Барселона\n"
            "или ответом на сообщение игрока: /addplayer Барселона\n"
            "(по @username находит тех, кто уже нажимал /start в боте)"
        )
        return
    ids = db["rosters"].setdefault(team.lower(), [])
    if uid not in ids:
        ids.append(uid)
    save()
    await update.message.reply_text(f"✅ {user_label(uid)} добавлен в «{esc(team)}»", parse_mode=HTML)


async def cmd_delplayer(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    uid, team = _parse_player_args(update, ctx)
    ids = db["rosters"].get(team.lower(), []) if team else []
    if not uid or uid not in ids:
        await update.message.reply_text("Такого игрока в этой команде нет. Формат как у /addplayer.")
        return
    ids.remove(uid)
    save()
    await update.message.reply_text(f"✅ {user_label(uid)} удалён из «{esc(team)}»", parse_mode=HTML)


async def cmd_roster(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        return
    team = " ".join(ctx.args).strip()
    if not team:
        rows = [f"• {esc(t)}: {len(ids)}" for t, ids in db["rosters"].items() if ids]
        await update.message.reply_text(
            "👥 <b>Составы</b>\n\n" + ("\n".join(rows) or "Пока пусто.") + "\n\n/roster Название — показать игроков",
            parse_mode=HTML,
        )
        return
    ids = db["rosters"].get(team.lower(), [])
    body = "\n".join(f"• {user_label(i)} — <code>{i}</code>" for i in ids) or "Пусто."
    await update.message.reply_text(f"👥 <b>{esc(team)}</b>\n\n{body}", parse_mode=HTML)


async def on_ban_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await safe_answer(q, "Только для админов", show_alert=True)
        return
    action, uid_s = q.data.split(":")
    uid = int(uid_s)
    if action == "ban":
        if is_admin(uid):
            await safe_answer(q, "Нельзя заблокировать админа", show_alert=True)
            return
        if uid not in db["banned"]:
            db["banned"].append(uid)
            save()
        await safe_answer(q, "Заблокирован")
        text = f"🚫 {user_label(uid)} заблокирован: отписи закрыты."
        kb = InlineKeyboardMarkup([[Btn("✅ Разблокировать", callback_data=f"unban:{uid}")]])
        try:
            await ctx.bot.send_message(uid, "🚫 Вы заблокированы админом и больше не можете отписываться.")
        except Exception:
            pass
    else:
        if uid in db["banned"]:
            db["banned"].remove(uid)
            save()
        await safe_answer(q, "Разблокирован")
        text = f"✅ {user_label(uid)} разблокирован."
        kb = InlineKeyboardMarkup([[Btn("🚫 Заблокировать снова", callback_data=f"ban:{uid}")]])
    try:
        await q.edit_message_text(text, reply_markup=kb, parse_mode=HTML)
    except BadRequest:
        pass


# ───────────────────────── создание матча ─────────────────────────

TEAM, KEY, WHEN, LEAD, WAIT = range(5)
MAX_IN_MATCH = 8


def teams_kb(prefix: str, exclude=()) -> InlineKeyboardMarkup:
    ex = {e.lower() for e in exclude}
    rows = []
    row = []
    for i, t in enumerate(db["teams"]):
        if not t or t.lower() in ex:
            continue
        row.append(Btn(t, callback_data=f"{prefix}:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([Btn("✖️ Отмена", callback_data="cancel")])
    return InlineKeyboardMarkup(rows)


def pick_hint() -> str:
    return "Выберите кнопкой или напишите название." if filled_teams() else "Напишите название."


async def new_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await safe_answer(q, "Нет доступа", show_alert=True)
        return ConversationHandler.END
    await safe_answer(q)
    ctx.user_data["m"] = {"teams": [], "n": 2}
    return await ask_team(update, ctx)


async def ask_team(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    m = ctx.user_data["m"]
    done = m["teams"]
    chosen = f"\nУже выбраны: {esc(', '.join(done))}" if done else ""
    await show(
        update,
        f"➕ <b>Новый матч</b>\n\nКоманда {len(done) + 1} из {m['n']}? {pick_hint()}{chosen}",
        teams_kb("tp", exclude=done),
    )
    return TEAM


async def _add_team(update: Update, ctx: ContextTypes.DEFAULT_TYPE, name: str):
    m = ctx.user_data["m"]
    if name.lower() in {t.lower() for t in m["teams"]}:
        await update.effective_message.reply_text("Эта команда уже выбрана. Выберите другую.", reply_markup=CANCEL_KB)
        return TEAM
    m["teams"].append(name)
    if len(m["teams"]) < m["n"]:
        return await ask_team(update, ctx)
    return await ask_key(update, ctx)


async def got_team_txt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    name = update.message.text.strip()[:40]
    if not name:
        return TEAM
    return await _add_team(update, ctx, name)


async def got_team_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    i = int(q.data.split(":")[1])
    if i >= len(db["teams"]) or not db["teams"][i]:
        return TEAM
    return await _add_team(update, ctx, db["teams"][i])


async def ask_key(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    teams = ctx.user_data["m"]["teams"]
    rows = [[Btn(f"🔑 {t}", callback_data=f"key:{i}")] for i, t in enumerate(teams, 1)]
    rows.append([Btn("Не указывать", callback_data="key:0")])
    rows.append([Btn("✖️ Отмена", callback_data="cancel")])
    await show(update, "Какая команда создаёт приватный сервер (🔑)?", InlineKeyboardMarkup(rows))
    return KEY


async def got_key(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    ctx.user_data["m"]["key"] = int(q.data.split(":")[1])
    await show(
        update,
        "Во сколько матч?\n\nФормат: <code>21:30</code> или <code>05.12 21:30</code>\n"
        f"Часовой пояс: {esc(TZ_NAME)}",
        CANCEL_KB,
    )
    return WHEN


async def got_when(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    dt = parse_when(update.message.text)
    if not dt:
        await update.message.reply_text("Не понял время. Пример: 21:30 или 05.12 21:30", reply_markup=CANCEL_KB)
        return WHEN
    if dt <= datetime.now(TZ):
        await update.message.reply_text("Это время уже прошло. Введите другое.", reply_markup=CANCEL_KB)
        return WHEN
    ctx.user_data["m"]["start"] = to_iso(dt)
    kb = InlineKeyboardMarkup(
        [
            [Btn(f"{n} мин", callback_data=f"lead:{n}") for n in (5, 10, 15, 20, 30)],
            [Btn("✖️ Отмена", callback_data="cancel")],
        ]
    )
    await update.message.reply_text(
        "За сколько минут до матча публиковать приглашение на отписи?\n"
        "Выберите кнопкой или напишите число.",
        reply_markup=kb,
    )
    return LEAD


async def got_lead_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    return await ask_wait(update, ctx, int(q.data.split(":")[1]))


async def got_lead_txt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    t = update.message.text.strip()
    if not t.isdigit() or not 0 <= int(t) <= 1440:
        await update.message.reply_text("Нужно число минут от 0 до 1440.", reply_markup=CANCEL_KB)
        return LEAD
    return await ask_wait(update, ctx, int(t))


async def ask_wait(update: Update, ctx: ContextTypes.DEFAULT_TYPE, lead: int):
    ctx.user_data["m"]["lead"] = lead
    kb = InlineKeyboardMarkup(
        [
            [Btn(f"{n} мин", callback_data=f"wait:{n}") for n in (10, 15)],
            [Btn("✖️ Отмена", callback_data="cancel")],
        ]
    )
    await show(
        update,
        "Сколько минут давать командам на отпись после публикации приглашения?\n"
        "Если команда не отпишется — бот сам напишет в канал счёт 3:0 (причина: неотпись).\n"
        "Выберите кнопкой или напишите число минут.",
        kb,
    )
    return WAIT


async def got_wait_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    return await finish_match(update, ctx, int(q.data.split(":")[1]))


async def got_wait_txt(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    t = update.message.text.strip()
    if not t.isdigit() or not 1 <= int(t) <= 180:
        await update.message.reply_text("Нужно число минут от 1 до 180.", reply_markup=CANCEL_KB)
        return WAIT
    return await finish_match(update, ctx, int(t))


async def finish_match(update: Update, ctx: ContextTypes.DEFAULT_TYPE, wait: int):
    uid = update.effective_user.id
    d = ctx.user_data.pop("m")
    lead = d["lead"]
    start = from_iso(d["start"])
    m = {
        "id": db["next_id"],
        "teams": d["teams"],
        "key": d.get("key", 0),
        "start": d["start"],
        "lead": lead,
        "wait": wait,
        "publish_at": to_iso(start - timedelta(minutes=lead)),
        "posted": False,
        "fails": 0,
        "by": uid,
    }
    db["next_id"] += 1
    db["matches"].append(m)
    save()
    warn = ""
    if not posts_chat():
        warn = "\n\n⚠️ Группа для приглашений не задана: добавьте переменную POSTS_CHAT_ID (Render → Environment)."
    await send_new(update, ctx, "✅ <b>Матч создан</b>\n\n" + match_line(m) + warn, main_menu(uid))
    return ConversationHandler.END


async def cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ctx.user_data.clear()
    uid = update.effective_user.id
    if update.callback_query:
        await safe_answer(update.callback_query)
        await show(update, "Отменено.", main_menu(uid))
    else:
        sent = await update.message.reply_text("Отменено.", reply_markup=main_menu(uid))
        if sent.chat.type != "private":
            register_panel(sent, uid)
    return ConversationHandler.END


# ───────────────────────── результаты матчей ─────────────────────────

MAX_RESULT_PHOTOS = 2
RES_CAPTION_MAX = 500
RES_TTL = 30 * 60  # диалог отправки результата «протухает», чтобы не перехватывать сообщения позже


def _res_new() -> dict:
    return {"photos": [], "caption": "", "ts": time.time()}


def res_active(ctx: ContextTypes.DEFAULT_TYPE):
    """Текущий диалог отправки результата (или None, если не начат / устарел)."""
    st = ctx.user_data.get("res")
    if not isinstance(st, dict):
        return None
    if time.time() - st.get("ts", 0) > RES_TTL:
        ctx.user_data.pop("res", None)
        return None
    return st


def res_text(st: dict, note: str = "") -> str:
    n = len(st["photos"])
    text = (note + "\n\n") if note else ""
    text += (
        "📊 <b>Отправка результата</b>\n\n"
        f"Пришлите 1–2 скриншота результата матча (максимум {MAX_RESULT_PHOTOS}) и подпись: "
        "команды и счёт. Подпись можно написать к фото или отдельным сообщением.\n\n"
        f"📷 Скриншотов: <b>{n}/{MAX_RESULT_PHOTOS}</b>\n"
        f"📝 Подпись: {esc(st['caption']) if st['caption'] else '<i>нет</i>'}"
    )
    if n and st["caption"]:
        text += "\n\nВсё готово — нажмите «✅ Отправить»."
    elif n:
        text += "\n\nОсталось добавить подпись — отправьте её текстом."
    return text


def res_kb(st: dict) -> InlineKeyboardMarkup:
    rows = []
    if st["photos"] and st["caption"]:
        rows.append([Btn("✅ Отправить", callback_data="rssend")])
    if st["photos"] or st["caption"]:
        rows.append([Btn("🗑 Начать заново", callback_data="rsclr")])
    rows.append([Btn("✖️ Отмена", callback_data="cancel")])
    return InlineKeyboardMarkup(rows)


async def res_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not q.message or q.message.chat.type != "private":
        await safe_answer(q, "Откройте бота в личных сообщениях, чтобы отправить результат.", show_alert=True)
        return
    await safe_answer(q)
    touch(update)
    if is_banned(uid):
        await show(update, "🚫 Вы заблокированы и не можете отправлять результаты.", BACK_KB)
        return
    if not results_chat():
        await show(update, "Приём результатов пока не настроен. Обратитесь к админу.", BACK_KB)
        return
    st = ctx.user_data["res"] = _res_new()
    await show(update, res_text(st), res_kb(st))


async def res_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    msg = update.message
    st = res_active(ctx)
    if not st:
        await msg.reply_text(
            "Чтобы отправить результат, нажмите «📊 Отправить результат» в меню, а затем пришлите скриншот.",
            reply_markup=BACK_KB,
        )
        return
    if is_banned(update.effective_user.id):
        return
    st["ts"] = time.time()
    if len(st["photos"]) >= MAX_RESULT_PHOTOS:
        await msg.reply_text(
            f"Можно прикрепить не больше {MAX_RESULT_PHOTOS} скриншотов. Нажмите «✅ Отправить» "
            "или «🗑 Начать заново».",
            reply_markup=res_kb(st),
        )
        return
    st["photos"].append(msg.photo[-1].file_id)
    if msg.caption and msg.caption.strip():
        st["caption"] = msg.caption.strip()[:RES_CAPTION_MAX]
    await msg.reply_text(res_text(st), parse_mode=HTML, reply_markup=res_kb(st))


async def res_caption(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    st = res_active(ctx)
    text = (update.message.text or "").strip()
    if not st or not text:
        return
    st["ts"] = time.time()
    st["caption"] = text[:RES_CAPTION_MAX]
    await update.message.reply_text(res_text(st), parse_mode=HTML, reply_markup=res_kb(st))


async def res_other(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    st = res_active(ctx)
    if not st:
        return
    await update.message.reply_text(
        "Пришлите результат именно как фото (скриншот), а не файлом.", reply_markup=res_kb(st)
    )


async def res_clear(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await safe_answer(update.callback_query)
    st = ctx.user_data["res"] = _res_new()
    await show(update, res_text(st, "Начнём заново."), res_kb(st))


async def res_send(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    st = res_active(ctx)
    if not st:
        await safe_answer(q, "Диалог устарел. Нажмите «📊 Отправить результат» и пришлите скриншот заново.", show_alert=True)
        return
    if is_banned(uid):
        await safe_answer(q, "Вы заблокированы.", show_alert=True)
        return
    if not st["photos"]:
        await safe_answer(q, "Сначала пришлите хотя бы один скриншот.", show_alert=True)
        return
    if not st["caption"]:
        await safe_answer(q, "Добавьте подпись — отправьте её текстом.", show_alert=True)
        return
    chat = results_chat()
    if not chat:
        await safe_answer(q, "Приём результатов не настроен.", show_alert=True)
        return
    try:
        first_id = st.get("first_msg")
        if not first_id:  # при повторной попытке фото второй раз не шлём
            if len(st["photos"]) == 1:
                sent = await ctx.bot.send_photo(chat, st["photos"][0])
                first_id = sent.message_id
            else:
                sent = await ctx.bot.send_media_group(
                    chat, [InputMediaPhoto(fid) for fid in st["photos"][:MAX_RESULT_PHOTOS]]
                )
                first_id = sent[0].message_id
            st["first_msg"] = first_id
        rid = db.get("next_res", 1)
        db["next_res"] = rid + 1
        card = await ctx.bot.send_message(
            chat,
            f"📊 <b>Результат #{rid}</b>\nИгрок: {_who_link(uid)}\n\n{esc(st['caption'])}",
            parse_mode=HTML,
            reply_markup=InlineKeyboardMarkup(
                [
                    [Btn("✅ Принять", callback_data=f"rr:a:{rid}"), Btn("❌ Отклонить", callback_data=f"rr:r:{rid}")],
                    [Btn("🚫 Бан", callback_data=f"rr:b:{rid}")],
                ]
            ),
            reply_parameters=ReplyParameters(message_id=first_id),
        )
    except Exception:
        log.exception("Не удалось отправить результат игрока %s", uid)
        await safe_answer(q, "Не удалось отправить результат админам. Попробуйте ещё раз позже.", show_alert=True)
        return
    results = db.setdefault("results", {})
    results[str(rid)] = {"uid": uid, "st": "pending", "chat": card.chat_id, "msg_id": card.message_id}
    while len(results) > 300:
        results.pop(next(iter(results)))
    save()
    await safe_answer(q)
    ctx.user_data.pop("res", None)
    await show(update, "✅ Результат отправлен админам на проверку. Ответ придёт сюда, в личку.", main_menu(uid))


def _result_notify_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[Btn("📊 Отправить результат", callback_data="res")], [Btn("⬅️ Меню", callback_data="menu")]])


async def on_result_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Кнопки под карточкой результата: Принять / Отклонить / Бан (нажимать могут только админы бота)."""
    q = update.callback_query
    admin = q.from_user
    if not is_admin(admin.id):
        await safe_answer(q, "Только для админов", show_alert=True)
        return
    _, act, rid = q.data.split(":")
    r = db.get("results", {}).get(rid)
    if not r or r.get("st") != "pending":
        await safe_answer(q, "Уже обработано или неактуально.", show_alert=True)
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return
    uid = r["uid"]
    base = getattr(q.message, "text_html", None) or ""
    who_admin = esc(admin.full_name)

    if act == "a":
        r["st"] = "ok"
        save()
        await safe_answer(q, "Принято")
        try:
            await q.edit_message_text(f"{base}\n\n✅ Принял: {who_admin}", parse_mode=HTML, reply_markup=None)
        except BadRequest:
            pass
        try:
            await ctx.bot.send_message(uid, f"✅ <b>Ваш результат #{rid} принят админом.</b>", parse_mode=HTML, reply_markup=BACK_KB)
        except Exception:
            log.debug("не удалось уведомить игрока %s о принятом результате", uid)

    elif act == "r":
        info = {
            "kind": "res", "rid": rid, "uid": uid,
            "chat": q.message.chat_id, "msg_id": q.message.message_id,
            "prompt_id": None, "text": base,
        }
        await ask_reject_reason(ctx, q, admin, info, f"результата #{rid} игрока {_who_link(uid)}")

    elif act == "b":
        if is_admin(uid):
            await safe_answer(q, "Нельзя заблокировать админа", show_alert=True)
            return
        if uid not in db["banned"]:
            db["banned"].append(uid)
        r["st"] = "ban"
        save()
        await safe_answer(q, "Заблокирован")
        try:
            await q.edit_message_text(
                f"{base}\n\n🚫 Заблокировал: {who_admin}",
                parse_mode=HTML,
                reply_markup=InlineKeyboardMarkup([[Btn("✅ Разблокировать", callback_data=f"unban:{uid}")]]),
            )
        except BadRequest:
            pass
        try:
            await ctx.bot.send_message(uid, "🚫 Вы заблокированы админом.")
        except Exception:
            pass


async def on_reason_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    ctx.bot_data.get("reasons", {}).pop(q.from_user.id, None)
    await safe_answer(q, "Отменено")
    try:
        await q.edit_message_text("Отменено. Карточка результата осталась в чате — можно нажать кнопку ещё раз.")
    except BadRequest:
        pass


async def finish_result_reject(update: Update, ctx: ContextTypes.DEFAULT_TYPE, info: dict, reason: str):
    admin = update.effective_user
    rid = info["rid"]
    r = db.get("results", {}).get(rid)
    if not r or r.get("st") != "pending" or r.get("uid") != info["uid"]:
        await update.message.reply_text("Это уже обработано другим админом или неактуально.")
        return
    r["st"] = "rej"
    save()
    delivered = True
    try:
        await ctx.bot.send_message(
            info["uid"],
            f"❌ <b>Админ отклонил ваш результат #{rid}.</b>\nПричина: {esc(reason)}\n\nМожете отправить результат заново.",
            parse_mode=HTML,
            reply_markup=_result_notify_kb(),
        )
    except Exception:
        log.exception("Не удалось написать игроку %s", info["uid"])
        delivered = False
    try:
        await ctx.bot.edit_message_text(
            f"{info['text']}\n\n❌ Отклонил: {esc(admin.full_name)}\nПричина: {esc(reason)}",
            chat_id=info["chat"],
            message_id=info["msg_id"],
            parse_mode=HTML,
            reply_markup=None,
        )
    except BadRequest:
        pass
    await update.message.reply_text(
        "✅ Причина отправлена игроку." if delivered else "⚠️ Отклонено, но игрок не получил сообщение (не запускал бота?)."
    )


REASON_TTL = 15 * 60  # запрос причины отклонения «протухает», чтобы не перехватить чужое сообщение админа


def reason_info(ctx, uid: int):
    """Актуальный запрос причины отклонения у админа (или None)."""
    reasons = ctx.bot_data.get("reasons", {})
    info = reasons.get(uid)
    if info and time.time() - info.get("ts", 0) > REASON_TTL:
        reasons.pop(uid, None)
        return None
    return info


async def ask_reject_reason(ctx, q, admin, info: dict, subject: str):
    """Просит админа написать причину отклонения. В канале - в личке (там нельзя ответить реплаем), в группе - реплаем."""
    who_admin = esc(admin.full_name)
    if q.message.chat.type == "channel":
        try:
            await ctx.bot.send_message(
                admin.id,
                f"✍️ Напишите <b>причину отклонения</b> {subject} — следующее ваше сообщение я передам игроку.",
                parse_mode=HTML,
                reply_markup=InlineKeyboardMarkup([[Btn("✖️ Отмена", callback_data="rrcancel")]]),
            )
        except Exception:
            await safe_answer(q, "Не могу написать вам в личку. Откройте бота, нажмите /start и повторите.", show_alert=True)
            return
        await safe_answer(q, "Напишите причину мне в личку — я передам её игроку.", show_alert=True)
    else:
        await safe_answer(q)
        try:
            prompt = await ctx.bot.send_message(
                q.message.chat_id,
                f'✍️ <a href="tg://user?id={admin.id}">{who_admin}</a>, ответьте <b>реплаем на это сообщение</b> '
                "причиной отклонения — я передам её игроку.\n(Можно также написать причину мне в личку.)",
                parse_mode=HTML,
                reply_parameters=ReplyParameters(message_id=q.message.message_id),
            )
        except Exception:
            log.exception("Не удалось запросить причину")
            return
        info["prompt_id"] = prompt.message_id
    info["ts"] = time.time()
    ctx.bot_data.setdefault("reasons", {})[admin.id] = info


# ───────────────────────── смена и жалоба на VIP-код ─────────────────────────


def _reset_vip(m: dict):
    """Сбрасывает текущий VIP-код матча (хост должен прислать новый)."""
    for k in ("vip", "vip_draft", "vip_ok", "vip_sent"):
        m.pop(k, None)
    m.get("rev", {}).pop("v", None)


async def request_host_resend(ctx, m: dict, note: str):
    """Хост должен прислать VIP-код заново (после подтверждённой жалобы)."""
    host = m.get("host_uid")
    _reset_vip(m)
    if host:
        db["await_vip"][str(host)] = m["id"]
    save()
    if host:
        text, kb = vip_prompt(m, host, note)
        try:
            await ctx.bot.send_message(host, text, parse_mode=HTML, reply_markup=kb)
        except Exception:
            log.exception("Не удалось запросить повторный VIP-код у игрока %s", host)


async def on_vipfix_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Кнопки под полученным VIP-кодом: vs - сменить VIP-код, vw - неправильный VIP-код."""
    q = update.callback_query
    uid = q.from_user.id
    ctx.user_data.pop("res", None)
    action, mid_s = q.data.split(":")
    m = find_match(int(mid_s))
    if not m:
        await safe_answer(q, "Матч уже неактуален.", show_alert=True)
        return
    if is_banned(uid):
        await safe_answer(q, "Вы заблокированы.", show_alert=True)
        return
    host, guest = m.get("host_uid"), m.get("guest_uid")
    base = getattr(q.message, "text_html", None) or ""
    if uid != guest or not m.get("vip_sent") or not m.get("vip"):
        await safe_answer(q, "Эта кнопка уже неактуальна.", show_alert=True)
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return
    if (m.get("rev", {}).get("w") or {}).get("st") == "pending":
        await safe_answer(q, "Жалоба уже на проверке у админов. Ждите решения.", show_alert=True)
        return
    teams = m_teams(m)
    my_idx = team_of(m, uid) or 1

    if action == "vs":
        # получатель сам становится хостом: присылает свой код, он идёт через админов к сопернику
        _reset_vip(m)
        m["host_uid"], m["guest_uid"] = uid, host
        m["swapped"] = True
        m["hand_pending"] = False
        if host:
            db["await_vip"].pop(str(host), None)
        db["await_vip"][str(uid)] = m["id"]
        save()
        await safe_answer(q)
        text, kb = vip_prompt(
            m,
            uid,
            "🔁 <b>Вы запросили смену VIP-кода.</b>\nСоздайте свой приватный сервер и пришлите код: "
            "он пройдёт проверку админов и уйдёт сопернику.",
        )
        await show(update, text, kb)
        if host:
            try:
                await ctx.bot.send_message(
                    host,
                    f"🔁 Игрок команды «{esc(teams[my_idx - 1])}» запросил смену VIP-кода и пришлёт свой код через бота. "
                    "Прежний код больше не нужен — новый придёт вам после проверки админами.",
                    reply_markup=BACK_KB,
                )
            except Exception:
                pass
        return

    # vw - неправильный VIP-код
    code = m["vip"]
    chat = review_chat()
    if not chat:
        # нет группы админов - принимаем жалобу сразу
        await safe_answer(q)
        await show(update, base + "\n\n⚠️ Вы сообщили, что код неправильный. Соперник пришлёт новый.", BACK_KB)
        await request_host_resend(ctx, m, "⚠️ Соперник сообщил, что VIP-код неправильный. Пришлите код ещё раз.")
        return
    host_club = esc(teams[(3 - my_idx) - 1])
    kb = InlineKeyboardMarkup(
        [
            [Btn("✅ Принять", callback_data=f"rw:a:{m['id']}"), Btn("❌ Отклонить", callback_data=f"rw:r:{m['id']}")],
            [Btn("🚫 Бан", callback_data=f"rw:b:{m['id']}")],
        ]
    )
    m.setdefault("rev", {})["w"] = {"st": "pending", "uid": uid, "code": code}
    save()
    try:
        await ctx.bot.send_message(
            chat,
            "⚠️ <b>Неправильный VIP-код</b>\n\n"
            f"Матч: {match_title(m)}\nЖалуется (клуб): <b>{esc(teams[my_idx - 1])}</b>\nИгрок: {_who_link(uid)}\n"
            f"Хост (клуб): <b>{host_club}</b>\n\nКод: <code>{esc(code)}</code>\n\n"
            "«Принять» — код действительно неправильный, хост пришлёт новый.",
            parse_mode=HTML,
            reply_markup=kb,
        )
    except Exception:
        log.exception("Не удалось отправить жалобу на VIP-код по матчу #%s", m["id"])
        m["rev"].pop("w", None)
        save()
        await safe_answer(q, "Не удалось отправить жалобу админам. Попробуйте позже.", show_alert=True)
        return
    await safe_answer(q)
    await show(update, base + "\n\n⏳ Жалоба на неправильный код отправлена админам. Ждите решения.", BACK_KB)


async def on_wrong_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Карточка жалобы на VIP-код: Принять / Отклонить / Бан (бан получает автор жалобы)."""
    q = update.callback_query
    admin = q.from_user
    if not is_admin(admin.id):
        await safe_answer(q, "Только для админов", show_alert=True)
        return
    _, act, mid_s = q.data.split(":")
    m = find_match(int(mid_s))
    rev = (m or {}).get("rev", {}).get("w")
    if not m or not rev or rev.get("st") != "pending":
        await safe_answer(q, "Уже обработано или неактуально.", show_alert=True)
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return
    uid = rev["uid"]
    base = getattr(q.message, "text_html", None) or ""
    who_admin = esc(admin.full_name)

    if act == "a":
        if m.get("vip") != rev.get("code"):
            m["rev"].pop("w", None)
            save()
            await safe_answer(q, "VIP-код уже изменился, жалоба неактуальна.", show_alert=True)
            try:
                await q.edit_message_reply_markup(reply_markup=None)
            except BadRequest:
                pass
            return
        m["rev"].pop("w", None)
        await safe_answer(q, "Принято")
        try:
            await q.edit_message_text(
                f"{base}\n\n✅ Принял: {who_admin}\nХост пришлёт код заново.", parse_mode=HTML, reply_markup=None
            )
        except BadRequest:
            pass
        await request_host_resend(
            ctx, m, "⚠️ Соперник сообщил, что VIP-код неправильный, админ это подтвердил. Пришлите VIP-код ещё раз."
        )
        try:
            await ctx.bot.send_message(
                uid,
                "✅ <b>Админ принял вашу жалобу.</b> Соперник пришлёт новый VIP-код — он придёт вам после проверки админами.",
                parse_mode=HTML,
                reply_markup=BACK_KB,
            )
        except Exception:
            log.debug("не удалось уведомить игрока %s о принятой жалобе", uid)

    elif act == "r":
        info = {
            "kind": "w", "mid": m["id"], "idx": 0, "uid": uid,
            "chat": q.message.chat_id, "msg_id": q.message.message_id,
            "prompt_id": None, "text": base,
        }
        await ask_reject_reason(ctx, q, admin, info, f"жалобы на VIP-код от игрока {_who_link(uid)}")

    elif act == "b":
        if is_admin(uid):
            await safe_answer(q, "Нельзя заблокировать админа", show_alert=True)
            return
        if uid not in db["banned"]:
            db["banned"].append(uid)
        m["rev"].pop("w", None)
        save()
        await safe_answer(q, "Заблокирован")
        try:
            await q.edit_message_text(
                f"{base}\n\n🚫 Заблокировал: {who_admin}",
                parse_mode=HTML,
                reply_markup=InlineKeyboardMarkup([[Btn("✅ Разблокировать", callback_data=f"unban:{uid}")]]),
            )
        except BadRequest:
            pass
        try:
            await ctx.bot.send_message(uid, "🚫 Вы заблокированы админом.")
        except Exception:
            pass


async def finish_wrong_reject(update: Update, ctx: ContextTypes.DEFAULT_TYPE, info: dict, reason: str):
    """Админ прислал причину отклонения жалобы на VIP-код."""
    admin = update.effective_user
    m = find_match(info["mid"])
    rev = (m or {}).get("rev", {}).get("w")
    if not m or not rev or rev.get("st") != "pending" or rev.get("uid") != info["uid"]:
        await update.message.reply_text("Это уже обработано другим админом или неактуально.")
        return
    m["rev"].pop("w", None)
    save()
    delivered = True
    try:
        await ctx.bot.send_message(
            info["uid"],
            f"❌ <b>Админ отклонил вашу жалобу на VIP-код.</b>\nПричина: {esc(reason)}",
            parse_mode=HTML,
        )
    except Exception:
        log.exception("Не удалось написать игроку %s", info["uid"])
        delivered = False
    if m.get("vip") == rev.get("code"):
        m["vip_sent"] = False  # присылаем код ещё раз, снова с кнопками
        await deliver_vip(ctx, m, notify_host=False)
    try:
        await ctx.bot.edit_message_text(
            f"{info['text']}\n\n❌ Отклонил: {esc(admin.full_name)}\nПричина: {esc(reason)}",
            chat_id=info["chat"],
            message_id=info["msg_id"],
            parse_mode=HTML,
            reply_markup=None,
        )
    except BadRequest:
        pass
    await update.message.reply_text(
        "✅ Причина отправлена игроку." if delivered else "⚠️ Отклонено, но игрок не получил сообщение (не запускал бота?)."
    )


# ───────────────────────── публикация приглашений ─────────────────────────


def invite_kb(m: dict, bot_username: str):
    if m.get("closed"):
        return None
    return InlineKeyboardMarkup(
        [[Btn("✍️ Отписаться", url=f"https://t.me/{bot_username}?start=sign_{m['id']}")]]
    )


async def post_invite(ctx: ContextTypes.DEFAULT_TYPE, m: dict):
    chat = posts_chat()
    if not chat:
        raise RuntimeError("группа для приглашений не задана")
    # Текст строим по «чистому» состоянию (все ❌), а в сам матч оно записывается только после успешной отправки:
    # при ошибке отправки старые отписи не теряются, а в новом приглашении не остаётся чужих ✅.
    fresh = {**m, "closed": False, "signed": [], "confirmed": [], "signers": {}}
    sent = await ctx.bot.send_message(
        chat,
        invite_text(fresh, ctx.bot.username),
        parse_mode=HTML,
        reply_markup=invite_kb(fresh, ctx.bot.username),
    )
    for k in ("vip", "vip_draft", "host_uid", "guest_uid", "vip_sent", "vip_ok", "rev", "swapped", "hand_pending", "hand_tries", "retry_at", "score_sent"):
        m.pop(k, None)
    for k in [k for k, v in db["await_vip"].items() if v == m["id"]]:
        db["await_vip"].pop(k, None)
    m["closed"] = False
    m["chat"] = sent.chat_id
    m["msg_id"] = sent.message_id
    m["signed"] = []
    m["confirmed"] = []
    m["signers"] = {}
    m["posted_at"] = to_iso(now_utc())


async def refresh_invite(ctx: ContextTypes.DEFAULT_TYPE, m: dict):
    """Перерисовывает пост приглашения: ❌ -> ✅ у отписавшихся команд. Ошибки не пробрасывает."""
    if not m.get("msg_id"):
        return
    try:
        await ctx.bot.edit_message_text(
            chat_id=m["chat"],
            message_id=m["msg_id"],
            text=invite_text(m, ctx.bot.username),
            parse_mode=HTML,
            reply_markup=invite_kb(m, ctx.bot.username),
        )
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            log.exception("Не удалось обновить приглашение #%s", m["id"])
    except Exception:
        log.exception("Не удалось обновить приглашение #%s (сеть/лимиты)", m["id"])


def find_match(mid: int):
    return next((x for x in db["matches"] if x["id"] == mid), None)


def team_of(m: dict, uid: int):
    """Номер команды (с 1), за которую отписался этот игрок в матче, или None."""
    for k, v in m.get("signers", {}).items():
        if v == uid:
            return int(k)
    return None


def match_title(m: dict) -> str:
    return " 🆚 ".join(esc(t) for t in m_teams(m))


def vip_prompt(m: dict, uid: int, note: str = ""):
    """Текст и кнопки с просьбой прислать VIP-код."""
    teams = m_teams(m)
    mine = team_of(m, uid) or 1
    opp_name = teams[(3 - mine) - 1]
    text = (note + "\n\n") if note else ""
    text += (
        "🔑 <b>Нужен VIP-код</b>\n"
        f"Матч: {match_title(m)}\n\n"
        f"Отправьте сюда сообщением VIP-код — бот перешлёт его игроку «{esc(opp_name)}»."
    )
    if not m.get("guest_uid"):
        text += "\n\n⏳ Соперник ещё не отписался — код придёт ему сразу после отписи."
    rows = []
    if not m.get("swapped"):
        if m.get("hand_tries", 0) < 2:
            text += "\n\nНе получается сделать VIP? Нажмите «Передать хост» — соперник получит запрос."
            rows.append([Btn("🔁 Передать хост", callback_data=f"hh:{m['id']}")])
        else:
            text += "\n\nПопытки передать хост закончились — нужно отправить VIP-код."
    rows.append([Btn("⬅️ Меню", callback_data="menu")])
    return text, InlineKeyboardMarkup(rows)


def vip_recv_kb(mid: int) -> InlineKeyboardMarkup:
    """Кнопки под полученным VIP-кодом."""
    return InlineKeyboardMarkup(
        [
            [Btn("🔁 Сменить VIP-код", callback_data=f"vs:{mid}")],
            [Btn("❌ Неправильный VIP-код", callback_data=f"vw:{mid}")],
        ]
    )


async def deliver_vip(ctx: ContextTypes.DEFAULT_TYPE, m: dict, notify_host: bool = True):
    """Отправляет сохранённый VIP-код игроку, отписавшемуся за соперника хоста."""
    code, guest, host = m.get("vip"), m.get("guest_uid"), m.get("host_uid")
    if not code or not guest or m.get("vip_sent") or not m.get("vip_ok", True):
        return
    gidx = team_of(m, guest)
    if gidx and (m.get("rev", {}).get(f"s{gidx}") or {}).get("st") == "pending":
        return  # отпись соперника ещё на проверке у админа - код отправим после одобрения
    try:
        await ctx.bot.send_message(
            guest,
            f"🔑 <b>VIP-код</b> для матча {match_title(m)}:\n\n<code>{esc(code)}</code>\n\n"
            "Код не подходит? Нажмите «❌ Неправильный VIP-код». Хотите создать свой сервер — «🔁 Сменить VIP-код».",
            parse_mode=HTML,
            reply_markup=vip_recv_kb(m["id"]),
        )
    except Exception:
        log.exception("Не удалось отправить VIP-код по матчу #%s", m["id"])
        if host and notify_host:
            try:
                await ctx.bot.send_message(
                    host, "⚠️ Не удалось отправить VIP-код сопернику (возможно, он не запускал бота). Передайте код вручную."
                )
            except Exception:
                pass
        return
    m["vip_sent"] = True
    save()
    if host and notify_host:
        try:
            await ctx.bot.send_message(host, "✅ VIP-код отправлен сопернику.", reply_markup=BACK_KB)
        except Exception:
            log.debug("не удалось уведомить хоста матча #%s", m["id"])


async def do_sign(uid: int, ctx: ContextTypes.DEFAULT_TYPE, mid: int, idx: int):
    """Отписывает игрока за команду №idx. Возвращает (текст ответа, нужно ли просить VIP-код)."""
    if is_banned(uid):
        return "🚫 Вы заблокированы.", False
    m = find_match(mid)
    if not m or not m.get("msg_id"):
        return "Это приглашение уже неактуально.", False
    if m.get("closed"):
        return "Время на отпись вышло.", False
    teams = m_teams(m)
    if not 1 <= idx <= len(teams):
        return "Такой команды в матче нет.", False
    signers = m.setdefault("signers", {})
    taken_slots(m)  # чистим «призраков»
    signed = m["signed"]
    if idx in signed:
        return f"За «{esc(teams[idx - 1])}» уже отписались ✅", False
    if team_of(m, uid):
        return "Вы уже отписались за другую команду в этом матче.", False
    signed.append(idx)
    signers[str(idx)] = uid
    key = m.get("key", 0)
    need_vip = False
    if len(teams) == 2 and key in (1, 2):
        if idx == key:
            m["host_uid"] = uid
            db["await_vip"][str(uid)] = m["id"]
            need_vip = True
        else:
            m["guest_uid"] = uid
    save()
    await refresh_invite(ctx, m)
    posted = await post_review(ctx, m, "s", idx, uid)
    if not posted:
        # некому проверять - отпись считается подтверждённой сразу
        m.setdefault("confirmed", []).append(idx)
        save()
        await refresh_invite(ctx, m)
    if len(teams) == 2 and key in (1, 2) and idx != key:
        await deliver_vip(ctx, m)
    note = f"✅ Команда «{esc(teams[idx - 1])}» отписалась."
    if posted:
        note += "\n⏳ Отпись отправлена админам на проверку."
        if need_vip:
            # VIP-код запросим только после того, как админ примет отпись
            db["await_vip"].pop(str(uid), None)
            save()
            need_vip = False
            note += " После одобрения я попрошу прислать VIP-код."
    return note, need_vip


async def handle_sign(update: Update, ctx: ContextTypes.DEFAULT_TYPE, mid: int):
    """Ссылка из приглашения: /start sign_<id> — открывает меню отписи."""
    await show_sign_menu(update, update.effective_user.id)


def taken_slots(m: dict) -> set:
    """Номера команд, за которые РЕАЛЬНО кто-то отписался (есть игрок в signers или отпись подтверждена).
    Список signed выравнивается по этим данным: «призраки» без игрока удаляются, поэтому клуб, за который
    никто не отписывался, всегда свободен и у него есть кнопка."""
    signers = m.get("signers") or {}
    taken = {int(k) for k, v in signers.items() if str(k).isdigit() and v}
    taken |= {int(i) for i in confirmed_list(m) if str(i).isdigit()}
    m["signed"] = sorted(taken)
    return taken


def open_invites() -> list:
    """Опубликованные приглашения, на которые ещё можно отписаться."""
    return [
        m
        for m in sorted(db["matches"], key=lambda x: x["start"])
        if m.get("posted") is True and m.get("msg_id") and not m.get("closed")
    ]


async def show_sign_menu(update: Update, uid: int, note: str = ""):
    head = (note + "\n\n") if note else ""
    if is_banned(uid):
        await show(update, "🚫 Вы заблокированы.", BACK_KB)
        return
    items = open_invites()
    if not items:
        await show(update, head + "Сейчас нет приглашений, на которые нужно отписаться.", BACK_KB)
        return
    lines, rows = [], []
    for m in items:
        teams = m_teams(m)
        taken = taken_slots(m)
        conf = set(confirmed_list(m))
        marks = [("✅" if i in conf else "🕓" if i in taken else "⏳") for i in range(1, len(teams) + 1)]
        status = "  ".join(f"{esc(t)} {mk}" for t, mk in zip(teams, marks))
        lines.append(f"<b>{match_title(m)}</b>\n{status}")
        mine = team_of(m, uid)
        if mine:
            mine_name = esc(teams[mine - 1]) if mine <= len(teams) else "?"
            lines[-1] += (
                f"\nВы уже отписались за «{mine_name}». За другую команду этого матча "
                "должен отписаться другой человек."
            )
            continue
        for i, t in enumerate(teams, 1):
            if i not in taken:
                rows.append([Btn(f"✍️ Отписаться за {t}"[:60], callback_data=f"dosign:{m['id']}:{i}")])
    rows = rows[:98]  # лимит Telegram на кнопки
    rows.append([Btn("⬅️ Меню", callback_data="menu")])
    text = head + "✍️ <b>Отписаться</b>\n\n" + "\n\n".join(lines)
    text += "\n\n✅ — отпись принята, 🕓 — ждёт проверки админа, ⏳ — клуб свободен."
    if len(rows) > 1:
        text += "\n\nВыберите команду, за которую отписываетесь. За каждую команду может отписаться только один человек."
    await show(update, text, InlineKeyboardMarkup(rows))


async def on_sign_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    await safe_answer(q)
    touch(update)
    ctx.user_data.pop("res", None)
    uid = q.from_user.id
    parts = q.data.split(":")
    if parts[0] == "signmenu":
        await show_sign_menu(update, uid)
        return
    if len(parts) < 3:  # старая кнопка без номера команды
        await show_sign_menu(update, uid, "Меню обновилось — выберите команду заново.")
        return
    mid, idx = int(parts[1]), int(parts[2])
    note, need_vip = await do_sign(uid, ctx, mid, idx)
    m = find_match(mid)
    if need_vip and m:
        text, kb = vip_prompt(m, uid, note)
        await show(update, text, kb)
    else:
        await show_sign_menu(update, uid, note)


# ───────────────────── проверка админами (отпись и VIP-код) ─────────────────────


def _who_link(uid: int) -> str:
    u = db["users"].get(str(uid), {})
    s = f'<a href="tg://user?id={uid}">{esc(u.get("name") or uid)}</a>'
    if u.get("username"):
        s += f" (@{esc(u['username'])})"
    return s + f" — <code>{uid}</code>"


async def post_review(ctx, m: dict, kind: str, idx: int, uid: int, code: str = "") -> bool:
    """Отправляет в группу проверки карточку для админа: Принять / Отклонить / Бан."""
    chat = review_chat()
    if not chat:
        return False
    key = "v" if kind == "v" else f"s{idx}"
    club = esc(m_teams(m)[idx - 1])
    if kind == "s":
        head = "✍️ <b>Отпись за клуб</b>"
        body = f"Клуб: <b>{club}</b>\nМатч: {match_title(m)}\nИгрок: {_who_link(uid)}"
    else:
        head = "🔑 <b>VIP-код</b>"
        body = (
            f"Матч: {match_title(m)}\nХост (клуб): <b>{club}</b>\nИгрок: {_who_link(uid)}\n\n"
            f"Код: <code>{esc(code)}</code>"
        )
    tail = f"{m['id']}:{idx}"
    kb = InlineKeyboardMarkup(
        [
            [Btn("✅ Принять", callback_data=f"rv:a:{kind}:{tail}"), Btn("❌ Отклонить", callback_data=f"rv:r:{kind}:{tail}")],
            [Btn("🚫 Бан", callback_data=f"rv:b:{kind}:{tail}")],
        ]
    )
    m.setdefault("rev", {})[key] = {"st": "pending", "uid": uid}
    save()
    try:
        await ctx.bot.send_message(chat, f"{head}\n\n{body}", parse_mode=HTML, reply_markup=kb)
        return True
    except Exception:
        log.exception("Не удалось отправить карточку проверки по матчу #%s", m["id"])
        m["rev"].pop(key, None)
        save()
        return False


def revoke_sign(m: dict, idx: int, uid: int):
    """Снимает отпись игрока за команду idx (клуб снова свободен)."""
    if idx in m.get("signed", []):
        m["signed"].remove(idx)
    if idx in m.get("confirmed", []):
        m["confirmed"].remove(idx)
    m.get("signers", {}).pop(str(idx), None)
    if m.get("host_uid") == uid:
        for k in ("host_uid", "vip", "vip_draft", "vip_ok", "vip_sent"):
            m.pop(k, None)
    if m.get("guest_uid") == uid:
        m.pop("guest_uid", None)
        m.pop("vip_sent", None)  # следующему отписавшемуся код должен уйти заново
    for k in ("swapped", "hand_pending"):
        m.pop(k, None)
    db["await_vip"].pop(str(uid), None)
    m.get("rev", {}).pop(f"s{idx}", None)
    m.get("rev", {}).pop("v", None)
    m.get("rev", {}).pop("w", None)


async def apply_reject(ctx, m: dict, kind: str, idx: int, uid: int, reason: str, banned: bool = False) -> bool:
    """Применяет отклонение/бан и пишет игроку причину. Возвращает True, если игрок получил сообщение."""
    club = esc(m_teams(m)[idx - 1])
    if kind == "v" and not banned:
        m.pop("vip", None)
        m.pop("vip_draft", None)
        m.pop("vip_ok", None)
        m.get("rev", {}).pop("v", None)
        db["await_vip"][str(uid)] = m["id"]
        save()
        text, kb = vip_prompt(m, uid, f"❌ <b>Админ отклонил VIP-код.</b>\nПричина: {esc(reason)}")
    else:
        revoke_sign(m, idx, uid)
        save()
        await refresh_invite(ctx, m)
        if banned:
            text, kb = "🚫 Вы заблокированы админом.\n" + (f"Причина: {esc(reason)}" if reason else ""), None
        else:
            text = f"❌ <b>Админ отклонил вашу отпись за «{club}».</b>\nПричина: {esc(reason)}"
            kb = InlineKeyboardMarkup([[Btn("✍️ Отписаться снова", callback_data="signmenu")]])
    try:
        await ctx.bot.send_message(uid, text, parse_mode=HTML, reply_markup=kb)
        return True
    except Exception:
        log.exception("Не удалось написать игроку %s", uid)
        return False


async def on_review_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    admin = q.from_user
    if not is_admin(admin.id):
        await safe_answer(q, "Только для админов", show_alert=True)
        return
    _, act, kind, mid_s, idx_s = q.data.split(":")
    mid, idx = int(mid_s), int(idx_s)
    m = find_match(mid)
    key = "v" if kind == "v" else f"s{idx}"
    rev = (m or {}).get("rev", {}).get(key)
    if not m or not rev or rev.get("st") != "pending":
        await safe_answer(q, "Уже обработано или неактуально.", show_alert=True)
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except BadRequest:
            pass
        return
    uid = rev["uid"]
    base = getattr(q.message, "text_html", None) or ""
    who_admin = esc(admin.full_name)

    if act == "a":
        rev["st"] = "ok"
        if kind == "v":
            m["vip_ok"] = True
        else:
            conf = m.setdefault("confirmed", [])
            if idx not in conf:
                conf.append(idx)
        save()
        await safe_answer(q, "Принято")
        try:
            await q.edit_message_text(f"{base}\n\n✅ Принял: {who_admin}", parse_mode=HTML, reply_markup=None)
        except BadRequest:
            pass
        if kind == "s":
            await refresh_invite(ctx, m)
        if kind == "v":
            await deliver_vip(ctx, m)
        elif m.get("guest_uid") == uid:
            await deliver_vip(ctx, m)  # отпись соперника хоста одобрена - можно отправить VIP-код
        elif m.get("host_uid") == uid and idx == m.get("key") and not m.get("vip"):
            # отпись хоста принята — теперь просим VIP-код
            db["await_vip"][str(uid)] = m["id"]
            save()
            text, kb = vip_prompt(m, uid, "✅ Админ принял вашу отпись.")
            try:
                await ctx.bot.send_message(uid, text, parse_mode=HTML, reply_markup=kb)
            except Exception:
                log.exception("Не удалось запросить VIP-код у игрока %s", uid)

    elif act == "r":
        await safe_answer(q)
        try:
            prompt = await ctx.bot.send_message(
                q.message.chat_id,
                f'✍️ <a href="tg://user?id={admin.id}">{who_admin}</a>, ответьте <b>реплаем на это сообщение</b> '
                "причиной отклонения — я передам её игроку.\n(Можно также написать причину мне в личку.)",
                parse_mode=HTML,
                reply_parameters=ReplyParameters(message_id=q.message.message_id),
            )
        except Exception:
            log.exception("Не удалось запросить причину")
            return
        ctx.bot_data.setdefault("reasons", {})[admin.id] = {
            "kind": kind, "mid": mid, "idx": idx, "uid": uid,
            "chat": q.message.chat_id, "msg_id": q.message.message_id,
            "prompt_id": prompt.message_id, "text": base, "ts": time.time(),
        }

    elif act == "b":
        if is_admin(uid):
            await safe_answer(q, "Нельзя заблокировать админа", show_alert=True)
            return
        if uid not in db["banned"]:
            db["banned"].append(uid)
        await safe_answer(q, "Заблокирован")
        await apply_reject(ctx, m, kind, idx, uid, "", banned=True)
        try:
            await q.edit_message_text(
                f"{base}\n\n🚫 Заблокировал: {who_admin}",
                parse_mode=HTML,
                reply_markup=InlineKeyboardMarkup([[Btn("✅ Разблокировать", callback_data=f"unban:{uid}")]]),
            )
        except BadRequest:
            pass


async def finish_reject(update: Update, ctx: ContextTypes.DEFAULT_TYPE, reason: str):
    """Админ прислал причину отклонения."""
    admin = update.effective_user
    info = reason_info(ctx, admin.id)
    if not info:
        return
    ctx.bot_data["reasons"].pop(admin.id, None)
    reason = reason.strip()[:500]
    if info.get("kind") == "res":
        await finish_result_reject(update, ctx, info, reason)
        return
    if info.get("kind") == "w":
        await finish_wrong_reject(update, ctx, info, reason)
        return
    m = find_match(info["mid"])
    key = "v" if info["kind"] == "v" else f"s{info['idx']}"
    rev = (m or {}).get("rev", {}).get(key)
    if not m or not rev or rev.get("st") != "pending" or rev.get("uid") != info["uid"]:
        await update.message.reply_text("Это уже обработано другим админом или неактуально.")
        return
    delivered = await apply_reject(ctx, m, info["kind"], info["idx"], info["uid"], reason)
    try:
        await ctx.bot.edit_message_text(
            f"{info['text']}\n\n❌ Отклонил: {esc(admin.full_name)}\nПричина: {esc(reason)}",
            chat_id=info["chat"],
            message_id=info["msg_id"],
            parse_mode=HTML,
            reply_markup=None,
        )
    except BadRequest:
        pass
    await update.message.reply_text(
        "✅ Причина отправлена игроку." if delivered else "⚠️ Отклонено, но игрок не получил сообщение (не запускал бота?)."
    )


async def on_reason_group(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Реплай админа на запрос причины в группе."""
    msg = update.message
    info = reason_info(ctx, update.effective_user.id)
    if not info or not msg.reply_to_message:
        return
    if msg.chat_id != info["chat"] or msg.reply_to_message.message_id != info["prompt_id"]:
        return
    await finish_reject(update, ctx, msg.text or "")


async def on_vip_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Текст в личке от игрока, у которого бот ждёт VIP-код."""
    uid = update.effective_user.id
    if is_admin(uid) and reason_info(ctx, uid):
        await finish_reject(update, ctx, update.message.text or "")
        return
    mid = db["await_vip"].get(str(uid))
    if not mid:
        if res_active(ctx):  # игрок в диалоге отправки результата - это подпись
            await res_caption(update, ctx)
        return
    if is_banned(uid):
        return
    m = find_match(mid)
    if not m or m.get("host_uid") != uid or m.get("vip"):
        db["await_vip"].pop(str(uid), None)
        save()
        return
    code = (update.message.text or "").strip()[:300]
    if not code:
        return
    m["vip_draft"] = code
    save()
    await update.message.reply_text(
        f"Ваш VIP-код:\n\n<code>{esc(code)}</code>\n\nОтправить его сопернику?",
        parse_mode=HTML,
        reply_markup=InlineKeyboardMarkup(
            [[Btn("✅ Отправить", callback_data=f"vc:{m['id']}"), Btn("✏️ Изменить", callback_data=f"ve:{m['id']}")]]
        ),
    )


async def on_host_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Передача хоста: hh — запрос, hy — принять, hn — отклонить."""
    q = update.callback_query
    uid = q.from_user.id
    ctx.user_data.pop("res", None)
    action, mid_s = q.data.split(":")
    m = find_match(int(mid_s))
    if not m:
        await safe_answer(q, "Матч уже неактуален.", show_alert=True)
        return
    host, guest = m.get("host_uid"), m.get("guest_uid")
    teams = m_teams(m)

    if action in ("vc", "ve"):
        if uid != host or m.get("vip"):
            await safe_answer(q, "Сейчас это недоступно.", show_alert=True)
            return
        if action == "ve":
            m.pop("vip_draft", None)
            db["await_vip"][str(uid)] = m["id"]
            save()
            await safe_answer(q)
            await show(update, "Отправьте новый VIP-код сообщением.", None)
            return
        code = m.pop("vip_draft", None)
        if not code:
            await safe_answer(q, "Сначала отправьте VIP-код сообщением.", show_alert=True)
            return
        m["vip"] = code
        db["await_vip"].pop(str(uid), None)
        m["vip_ok"] = True
        save()
        await safe_answer(q)
        if review_chat():
            m["vip_ok"] = False
            if await post_review(ctx, m, "v", team_of(m, uid) or 1, uid, code):
                await show(
                    update,
                    "⏳ VIP-код отправлен админам на проверку. После одобрения он уйдёт сопернику.",
                    BACK_KB,
                )
                return
            m["vip_ok"] = True  # группа недоступна — отправляем как раньше
        if guest:
            await show(update, "⏳ Отправляю код сопернику…", None)
            await deliver_vip(ctx, m)
        else:
            await show(
                update,
                "✅ Код подтверждён. Соперник ещё не отписался — отправлю ему код сразу после отписи.",
                BACK_KB,
            )

    elif action == "hh":
        if uid != host or m.get("swapped") or m.get("vip"):
            await safe_answer(q, "Сейчас это недоступно.", show_alert=True)
            return
        if m.get("hand_pending"):
            await safe_answer(q, "Запрос уже отправлен, ждём ответ.", show_alert=True)
            return
        if m.get("hand_tries", 0) >= 2:
            await safe_answer(q, "Попытки передать хост закончились.", show_alert=True)
            return
        if not guest:
            await safe_answer(q, "Соперник ещё не отписался — передать хост пока некому.", show_alert=True)
            return
        my_team = teams[(team_of(m, uid) or 1) - 1]
        try:
            await ctx.bot.send_message(
                guest,
                "🔁 <b>Передача хоста</b>\n\n"
                f"Игрок команды «{esc(my_team)}» не может создать приватный сервер "
                f"и просит вас взять хост в матче {match_title(m)}.\n\n"
                "Если примете — VIP-код придётся прислать вам, а он уйдёт сопернику.",
                parse_mode=HTML,
                reply_markup=InlineKeyboardMarkup(
                    [[Btn("✅ Принять", callback_data=f"hy:{m['id']}"), Btn("❌ Отклонить", callback_data=f"hn:{m['id']}")]]
                ),
            )
        except Exception:
            log.exception("Не удалось отправить запрос на передачу хоста")
            await safe_answer(q, "Не удалось отправить запрос сопернику.", show_alert=True)
            return
        m["hand_tries"] = m.get("hand_tries", 0) + 1
        m["hand_pending"] = True
        m.pop("vip_draft", None)
        db["await_vip"].pop(str(uid), None)
        save()
        await safe_answer(q)
        await show(update, "⏳ Запрос на передачу хоста отправлен сопернику. Ждём ответ.", BACK_KB)

    elif action == "hy":
        if uid != guest or not m.get("hand_pending"):
            await safe_answer(q, "Запрос уже неактуален.", show_alert=True)
            return
        m["host_uid"], m["guest_uid"] = uid, host
        m["swapped"] = True
        m["hand_pending"] = False
        db["await_vip"].pop(str(host), None)
        db["await_vip"][str(uid)] = m["id"]
        save()
        await safe_answer(q)
        text, kb = vip_prompt(m, uid, "✅ Вы приняли хост.")
        await show(update, text, kb)
        try:
            await ctx.bot.send_message(
                host,
                "✅ Соперник принял хост. Он пришлёт VIP-код, а бот перешлёт его вам.",
                reply_markup=BACK_KB,
            )
        except Exception:
            pass

    elif action == "hn":
        if uid != guest or not m.get("hand_pending"):
            await safe_answer(q, "Запрос уже неактуален.", show_alert=True)
            return
        m["hand_pending"] = False
        db["await_vip"][str(host)] = m["id"]
        save()
        await safe_answer(q)
        await show(update, "Вы отклонили передачу хоста.", BACK_KB)
        text, kb = vip_prompt(m, host, "❌ Противоположная команда отказалась брать хост.")
        try:
            await ctx.bot.send_message(host, text, reply_markup=kb, parse_mode=HTML)
        except Exception:
            pass


def tech_loss_text(teams: list, losers: list) -> str:
    """Сообщение о техническом поражении. losers - номера проигравших команд (с 1); обе - счёт 3:3."""
    t1, t2 = esc(teams[0]), esc(teams[1])
    head = "🔔 ТЕХНИЧЕСКОЕ ПОРАЖЕНИЕ 🔔\n—————————\n"
    if len(losers) == 2:
        return (
            head
            + f"{t1} — 3:3 ❌ (Техническое-Поражение)\n"
            + f"{t2} — 3:3 ❌ (Техническое-Поражение)\n\n"
            + f"Итог: {t1} 3:3 {t2}"
        )
    win, lose = (t2, t1) if losers == [1] else (t1, t2)
    return (
        head
        + f"{win} — Победил ✅ (Авто-Победа)\n"
        + f"{lose} — 0:3 ❌ (Техническое-Поражение)\n\n"
        + f"Итог: {win} 3:0 {lose}"
    )


async def send_auto_score(ctx: ContextTypes.DEFAULT_TYPE, m: dict, text: str):
    chat = tech_chat()
    try:
        if not chat:
            raise RuntimeError("не задан TECH_LOSS_CHAT_ID")
        await ctx.bot.send_message(chat, text, parse_mode=HTML)
    except Exception as e:
        log.exception("Не удалось отправить авто-счёт по матчу #%s", m["id"])
        try:
            await ctx.bot.send_message(m.get("by") or OWNER_ID, f"⚠️ Не удалось отправить авто-счёт по матчу #{m['id']}: {e}")
        except Exception:
            pass


async def check_deadline(ctx: ContextTypes.DEFAULT_TYPE, m: dict, now: datetime) -> bool:
    """Если время на отпись вышло — закрывает отпись и пишет в канал автоматический счёт."""
    if m.get("closed") or not m.get("msg_id"):
        return False
    started = m.get("posted_at") or m.get("publish_at")
    if not started:
        return False
    if now < from_iso(started) + timedelta(minutes=int(m.get("wait", 15))):
        return False
    m["closed"] = True
    teams = m_teams(m)
    signed = taken_slots(m)
    missing = [i for i in range(1, len(teams) + 1) if i not in signed]
    if missing and len(teams) == 2:
        text = tech_loss_text(teams, missing)
        m["score_sent"] = True
        await send_auto_score(ctx, m, text)
    await refresh_invite(ctx, m)
    return True


async def _notify_creator(ctx: ContextTypes.DEFAULT_TYPE, m: dict, text: str):
    try:
        await ctx.bot.send_message(m.get("by") or OWNER_ID, text)
    except Exception:
        log.debug("не удалось уведомить создателя матча #%s", m.get("id"))


async def _tick_match(ctx: ContextTypes.DEFAULT_TYPE, m: dict, now: datetime) -> bool:
    """Обрабатывает один матч. Возвращает True, если данные изменились."""
    start = from_iso(m["start"])
    if now - start > timedelta(days=2):
        db["matches"].remove(m)
        return True
    if m["posted"] is True:
        return await check_deadline(ctx, m, now)
    if m["posted"] or now < from_iso(m["publish_at"]):
        return False
    if now > start + timedelta(minutes=30):
        m["posted"] = "skipped"
        if m.get("fails"):
            await _notify_creator(ctx, m, f"⚠️ Приглашение для матча #{m['id']} так и не удалось опубликовать.")
        return True
    if m.get("retry_at") and now < from_iso(m["retry_at"]):
        return False
    try:
        await post_invite(ctx, m)
        m["posted"] = True
        m.pop("retry_at", None)
    except Exception as e:
        # повторяем с паузой до тех пор, пока приглашение ещё имеет смысл (раньше сдавались после 3 быстрых попыток)
        m["fails"] = m.get("fails", 0) + 1
        m["retry_at"] = to_iso(now + timedelta(seconds=min(300, 20 * m["fails"])))
        log.exception("Не удалось опубликовать приглашение #%s", m["id"])
        if m["fails"] == 3:
            await _notify_creator(
                ctx, m, f"⚠️ Не удалось опубликовать приглашение для матча #{m['id']}: {e}\nБот продолжает пробовать."
            )
    return True


_last_gist_try = 0.0


async def tick(ctx: ContextTypes.DEFAULT_TYPE):
    global db, _gist_synced, _last_gist_try
    if not _gist_synced and time.time() - _last_gist_try > 60:
        _last_gist_try = time.time()
        data = await asyncio.to_thread(gist_pull, 1)
        if data is not None:
            if data and (_stamp(data) > _stamp(db) or (not db["matches"] and not filled_teams())):
                db = {**copy.deepcopy(DEFAULT_DB), **data}
                normalize()
                fit_slots()
                log.info("Данные из Gist загружены")
            _gist_synced = True
            save()
    now = now_utc()
    changed = False
    for m in list(db["matches"]):
        try:
            if await _tick_match(ctx, m, now):
                changed = True
        except Exception:
            log.exception("Ошибка при обработке матча #%s", m.get("id"))
    if changed:
        save()


async def on_stale(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """Кнопка без обработчика (например, диалог сбросился после перезапуска бота)."""
    await safe_answer(update.callback_query, "Эта кнопка устарела. Нажмите /start, чтобы открыть меню.", show_alert=True)


async def on_error(update, ctx: ContextTypes.DEFAULT_TYPE):
    log.error("Ошибка в обработчике", exc_info=ctx.error)
    try:
        if isinstance(update, Update) and update.callback_query:
            await safe_answer(update.callback_query, "⚠️ Что-то пошло не так, попробуйте ещё раз.", show_alert=True)
    except Exception:
        pass


# ───────────────────────── запуск ─────────────────────────


class _Ping(BaseHTTPRequestHandler):
    def _ok(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()

    def do_GET(self):
        self._ok()
        self.wfile.write(b"ok")

    def do_HEAD(self):
        self._ok()

    def log_message(self, *args):
        pass


def keepalive():
    try:
        port = int(os.getenv("PORT", "10000"))
        HTTPServer(("0.0.0.0", port), _Ping).serve_forever()
    except Exception:
        log.exception("Не удалось запустить keepalive-сервер")


async def on_startup(app: Application):
    """При запуске проверяет чаты и сообщает владельцу, если с каким-то есть проблема."""
    try:
        report = await check_chats(app.bot)
        log.info("Проверка чатов:\n%s", re.sub(r"<[^>]+>", "", report))
        if "❌" in report:
            await app.bot.send_message(
                OWNER_ID, "⚠️ <b>Проблемы с чатами при запуске бота</b>\n\n" + report, parse_mode=HTML
            )
    except Exception:
        log.exception("Не удалось проверить чаты при запуске")


def main():
    if not BOT_TOKEN or not OWNER_ID:
        raise SystemExit("Задайте переменные окружения BOT_TOKEN и OWNER_ID")
    load()
    threading.Thread(target=_gist_worker, daemon=True).start()
    threading.Thread(target=keepalive, daemon=True).start()
    if GIST_ID and GIST_TOKEN and _gist_synced:
        save()  # выравниваем Gist с загруженными данными

    app = Application.builder().token(BOT_TOKEN).post_init(on_startup).build()
    private = filters.ChatType.PRIVATE
    text_only = filters.TEXT & ~filters.COMMAND  # диалоги работают и в личке, и в группе (для того, кто в диалоге)
    private_text = filters.TEXT & ~filters.COMMAND & private
    cancel_fallbacks = [
        CommandHandler("cancel", cancel),
        CallbackQueryHandler(cancel, pattern="^(cancel|menu)$"),
    ]

    app.add_handler(
        ConversationHandler(
            entry_points=[CallbackQueryHandler(new_start, pattern="^new$")],
            states={
                TEAM: [
                    CallbackQueryHandler(got_team_cb, pattern=r"^tp:\d+$"),
                    MessageHandler(text_only, got_team_txt),
                ],
                KEY: [CallbackQueryHandler(got_key, pattern=r"^key:\d+$")],
                WHEN: [MessageHandler(text_only, got_when)],
                LEAD: [
                    CallbackQueryHandler(got_lead_cb, pattern=r"^lead:\d+$"),
                    MessageHandler(text_only, got_lead_txt),
                ],
                WAIT: [
                    CallbackQueryHandler(got_wait_cb, pattern=r"^wait:\d+$"),
                    MessageHandler(text_only, got_wait_txt),
                ],
            },
            fallbacks=cancel_fallbacks,
            allow_reentry=True,
        )
    )
    app.add_handler(
        ConversationHandler(
            entry_points=[CallbackQueryHandler(tadd_start, pattern="^tadd$")],
            states={TA_NAME: [MessageHandler(text_only, tadd_names)]},
            fallbacks=cancel_fallbacks,
            allow_reentry=True,
        )
    )
    app.add_handler(
        ConversationHandler(
            entry_points=[CallbackQueryHandler(sc_start, pattern="^slotcount$")],
            states={
                SC_NUM: [
                    CallbackQueryHandler(sc_cb, pattern=r"^sc:\d+$"),
                    MessageHandler(text_only, sc_txt),
                ]
            },
            fallbacks=cancel_fallbacks,
            allow_reentry=True,
        )
    )
    app.add_handler(
        ConversationHandler(
            entry_points=[CallbackQueryHandler(slot_start, pattern=r"^slot:\d+$")],
            states={
                SL_NAME: [
                    CallbackQueryHandler(slot_clear, pattern="^sclr$"),
                    MessageHandler(text_only, slot_name),
                ]
            },
            fallbacks=cancel_fallbacks,
            allow_reentry=True,
        )
    )
    app.add_handler(CallbackQueryHandler(res_start, pattern="^res$"))
    app.add_handler(CallbackQueryHandler(res_send, pattern="^rssend$"))
    app.add_handler(CallbackQueryHandler(res_clear, pattern="^rsclr$"))
    app.add_handler(MessageHandler(filters.PHOTO & private, res_photo))
    app.add_handler(MessageHandler(filters.Document.IMAGE & private, res_other))
    app.add_handler(CallbackQueryHandler(panel_gate), group=-1)
    app.add_handler(CommandHandler(["start", "menu"], cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(MessageHandler(filters.UpdateType.CHANNEL_POST & filters.Regex(r"^/id(@\w+)?\s*$"), cmd_id_channel))
    app.add_handler(MessageHandler(private & filters.FORWARDED, on_forwarded_id), group=-1)
    app.add_handler(CommandHandler("chats", cmd_chats))
    app.add_handler(CommandHandler("addadmin", cmd_addadmin))
    app.add_handler(CommandHandler("deladmin", cmd_deladmin))
    app.add_handler(CommandHandler("admins", cmd_admins))
    app.add_handler(CommandHandler("setuser", cmd_setuser))
    app.add_handler(CommandHandler("ban", cmd_ban))
    app.add_handler(CommandHandler("unban", cmd_unban))
    app.add_handler(CommandHandler("banned", cmd_banned))
    app.add_handler(CommandHandler("addplayer", cmd_addplayer))
    app.add_handler(CommandHandler("delplayer", cmd_delplayer))
    app.add_handler(CommandHandler("roster", cmd_roster))
    app.add_handler(CallbackQueryHandler(on_sign_cb, pattern=r"^(signmenu|dosign:\d+(:\d+)?)$"))
    app.add_handler(CallbackQueryHandler(on_host_cb, pattern=r"^(hh|hy|hn|vc|ve):\d+$"))
    app.add_handler(CallbackQueryHandler(on_review_cb, pattern=r"^rv:[arb]:[sv]:\d+:\d+$"))
    app.add_handler(CallbackQueryHandler(on_vipfix_cb, pattern=r"^(vs|vw):\d+$"))
    app.add_handler(CallbackQueryHandler(on_wrong_cb, pattern=r"^rw:[arb]:\d+$"))
    app.add_handler(CallbackQueryHandler(on_result_cb, pattern=r"^rr:[arb]:\d+$"))
    app.add_handler(CallbackQueryHandler(on_reason_cancel, pattern="^rrcancel$"))
    app.add_handler(CallbackQueryHandler(on_ban_cb, pattern=r"^(ban|unban):\d+$"))
    app.add_handler(CallbackQueryHandler(on_cb, pattern=r"^(menu|help|chk|list|settings|admins|teams|bans|lunban:\d+|del:\d+|pub:\d+)$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.GROUPS, on_reason_group))
    app.add_handler(MessageHandler(private_text, on_vip_text))
    app.add_handler(CallbackQueryHandler(cancel, pattern="^cancel$"))  # «Отмена» после перезапуска, когда диалог уже сброшен
    app.add_handler(CallbackQueryHandler(on_stale))  # самым последним: ловит все кнопки без обработчика
    app.add_error_handler(on_error)

    if app.job_queue is None:
        raise SystemExit('Нужен job-queue: pip install "python-telegram-bot[job-queue]"')
    app.job_queue.run_repeating(tick, interval=15, first=5)
    log.info("Бот запущен")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
