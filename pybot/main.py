"""Telegram-бот проверки оплаты книжного сообщества (aiogram 3)."""
import asyncio
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiohttp
from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import JOIN_TRANSITION, ChatMemberUpdatedFilter, Command, CommandObject
from aiogram.types import CallbackQuery, ChatMemberUpdated, InlineKeyboardMarkup, Message, User
from aiogram.utils.keyboard import InlineKeyboardBuilder
from dotenv import load_dotenv

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("club-bot")

DAY = 24 * 3600
REMINDER_DAYS = [1, 3]  # предупреждения за 1 и за 3 дня (от самого срочного)
PLAN_DAYS = {"month": 45, "quarter": 105}  # срок доступа в днях: 1 мес = 45, 3 мес = 105


def need(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(f"Не задана переменная {name} в pybot/.env (см. README.md)")
    return value


def ids(raw: str) -> list[int]:
    return [int(x) for x in raw.replace(" ", "").split(",") if x.strip("-").isdigit()]


TOKEN = need("BOT_TOKEN")
ADMIN_IDS = ids(need("ADMIN_TG_IDS"))  # команды /members, /grant
# Кому приходят чеки и кто нажимает «Подтвердить» (по умолчанию — все админы)
RECEIPT_IDS = ids(os.getenv("RECEIPT_TG_IDS", "")) or ADMIN_IDS
CHAT_IDS = ids(need("GROUP_CHAT_IDS"))
PAYMENT_DETAILS = need("PAYMENT_DETAILS").replace("\\n", "\n")
CONTENT_URL = os.getenv("CONTENT_URL", "").strip()
# Отправка данных на сайт (страница «Оплаты» в админке). Необязательно.
SYNC_URL = os.getenv("SITE_SYNC_URL", "").strip()
SYNC_SECRET = os.getenv("BOT_SYNC_SECRET", "").strip()
if not ADMIN_IDS or not CHAT_IDS:
    raise SystemExit("ADMIN_TG_IDS и GROUP_CHAT_IDS должны содержать числовые id через запятую")


# ───────────── Тарифы (цены берутся с сайта, иначе из .env) ─────────────

_plans_cache: tuple[float, dict] | None = None


async def get_plans() -> dict:
    global _plans_cache
    if _plans_cache and time.time() - _plans_cache[0] < 300:
        return _plans_cache[1]
    plans = {
        "month": {"name": "1 месяц", "price": int(os.getenv("PRICE_MONTH", "2000"))},
        "quarter": {"name": "3 месяца", "price": int(os.getenv("PRICE_QUARTER", "4000"))},
    }
    if CONTENT_URL:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
                async with s.get(CONTENT_URL) as r:
                    data = await r.json()
            for key, item in zip(("month", "quarter"), data["plans"]):
                plans[key] = {"name": str(item["name"]), "price": int(item["price"])}
        except Exception as e:  # сайт недоступен — используем запасные значения
            log.warning("Не удалось получить цены с сайта: %s", e)
    _plans_cache = (time.time(), plans)
    return plans


# ───────────── Хранилище ─────────────

DATA_FILE = BASE / "data" / "members.json"


class Store:
    def __init__(self) -> None:
        self.db = {"members": {}, "requests": {}, "pending_plan": {}, "receipts": []}
        try:
            self.db.update(json.loads(DATA_FILE.read_text("utf-8")))
        except (FileNotFoundError, json.JSONDecodeError):
            pass

    def save(self) -> None:
        DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = DATA_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.db, ensure_ascii=False, indent=2), "utf-8")
        tmp.replace(DATA_FILE)
        schedule_sync()


store = Store()
members: dict = store.db["members"]
requests: dict = store.db["requests"]


# ───────────── Отправка данных на сайт ─────────────

_sync_handle: asyncio.TimerHandle | None = None
_sync_tasks: set[asyncio.Task] = set()


def build_snapshot() -> dict:
    recent = sorted(requests.values(), key=lambda r: -r["created_at"])[:2000]
    return {
        "members": [
            {"userId": m["user_id"], "name": m["name"], "username": m.get("username") or "",
             "plan": m["plan"], "expiresAt": m["expires_at"]}
            for m in members.values()
        ],
        "requests": [
            {"id": r["id"], "userId": r["user_id"], "name": r["name"], "username": r.get("username") or "",
             "plan": r["plan"], "amount": r["amount"], "status": r["status"], "createdAt": r["created_at"]}
            for r in recent
        ],
    }


async def push_snapshot() -> None:
    if not (SYNC_URL and SYNC_SECRET):
        return
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as s:
            async with s.post(SYNC_URL, json=build_snapshot(), headers={"Authorization": f"Bearer {SYNC_SECRET}"}) as r:
                if r.status != 200:
                    log.warning("Сайт не принял данные: HTTP %s", r.status)
    except Exception as e:
        log.warning("Не удалось отправить данные на сайт: %s", e)


def schedule_sync() -> None:
    """Отправить данные на сайт через 3 секунды после последнего изменения."""
    global _sync_handle
    if not (SYNC_URL and SYNC_SECRET):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if _sync_handle:
        _sync_handle.cancel()

    def fire() -> None:
        task = loop.create_task(push_snapshot())
        _sync_tasks.add(task)
        task.add_done_callback(_sync_tasks.discard)

    _sync_handle = loop.call_later(3, fire)


def is_active(m: dict | None) -> bool:
    return bool(m and m["expires_at"] > time.time())


def fmt_date(ts: float) -> str:
    months = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
    d = datetime.fromtimestamp(ts)
    return f"{d.day} {months[d.month - 1]} {d.year}"


def money(n: int) -> str:
    return f"{n:,}".replace(",", " ") + " сом"


def full_name(u) -> str:
    return " ".join(p for p in (u.first_name, u.last_name) if p)


async def plan_keyboard() -> InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for key, p in (await get_plans()).items():
        kb.button(text=f"{p['name']} — {money(p['price'])}", callback_data=f"plan:{key}")
    kb.adjust(1)
    return kb.as_markup()


async def safe_send(bot: Bot, chat_id: int, text: str, **kw) -> bool:
    try:
        await bot.send_message(chat_id, text, **kw)
        return True
    except Exception as e:  # пользователь мог заблокировать бота
        log.warning("Не удалось написать %s: %s", chat_id, e)
        return False


async def invite_links(bot: Bot, user_id: int) -> list[str]:
    links = []
    for chat_id in CHAT_IDS:
        link = await bot.create_chat_invite_link(
            chat_id,
            name=f"user {user_id}"[:32],
            member_limit=1,
            expire_date=datetime.now(timezone.utc) + timedelta(days=3),
        )
        links.append(link.invite_link)
    return links


async def in_chats(bot: Bot, uid: int) -> bool:
    for chat_id in CHAT_IDS:
        try:
            st = (await bot.get_chat_member(chat_id, uid)).status
        except Exception:
            return False
        if st in ("left", "kicked"):
            return False
    return True


router = Router()
private = F.chat.type == "private"

# ───────────── Участник ─────────────


@router.message(Command("start"), private)
async def cmd_start(m: Message) -> None:
    mem = members.get(str(m.from_user.id))
    status = f"\n\nВаш абонемент на офлайн-встречи активен до {fmt_date(mem['expires_at'])}. Можно продлить заранее." if is_active(mem) else ""
    await m.answer(
        f"Здравствуйте! Это бот книжного сообщества по психологии. Выберите тариф, чтобы вступить или продлить участие.{status}",
        reply_markup=await plan_keyboard(),
    )


@router.callback_query(F.data.regexp(r"^plan:(month|quarter)$"))
async def on_plan(cb: CallbackQuery) -> None:
    key = cb.data.split(":")[1]
    plan = (await get_plans())[key]
    await cb.answer()
    if any(r["user_id"] == cb.from_user.id and r["status"] == "pending" for r in requests.values()):
        await cb.message.answer("Ваш чек уже на проверке — обычно это занимает немного времени. Мы напишем вам.")
        return
    store.db["pending_plan"][str(cb.from_user.id)] = key
    store.save()
    await cb.message.answer(
        f"Тариф: {plan['name']}, {money(plan['price'])}\n\nРеквизиты для оплаты:\n{PAYMENT_DETAILS}\n\n"
        "После перевода пришлите сюда скриншот или фото чека (одним сообщением)."
    )


@router.message(F.photo | F.document, private)
async def on_receipt(m: Message, bot: Bot) -> None:
    uid = m.from_user.id
    if uid in RECEIPT_IDS:
        return
    plan_key = store.db["pending_plan"].get(str(uid))
    if not plan_key:
        await m.answer("Сначала выберите тариф:", reply_markup=await plan_keyboard())
        return

    file_uid = m.photo[-1].file_unique_id if m.photo else m.document.file_unique_id
    if file_uid in store.db["receipts"]:
        await m.answer("Этот чек уже был отправлен ранее. Пришлите актуальный чек об оплате.")
        return

    plan = (await get_plans())[plan_key]
    req_id = f"{int(time.time() * 1000):x}{uid:x}"
    requests[req_id] = {
        "id": req_id, "user_id": uid, "username": m.from_user.username, "name": full_name(m.from_user),
        "plan": plan_key, "amount": plan["price"], "status": "pending", "created_at": time.time(),
    }
    store.db["receipts"].append(file_uid)
    store.db["pending_plan"].pop(str(uid), None)
    store.save()

    handle = f" (@{m.from_user.username})" if m.from_user.username else ""
    caption = (
        f"💳 Новая оплата\n{full_name(m.from_user)}{handle}\n"
        f"Тариф: {plan['name']} — {money(plan['price'])}\nСверьте сумму и получателя в банковском приложении."
    )
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Подтвердить", callback_data=f"ok:{req_id}")
    kb.button(text="❌ Отклонить", callback_data=f"no:{req_id}")
    for admin in RECEIPT_IDS:
        try:
            await bot.copy_message(admin, m.chat.id, m.message_id, caption=caption, reply_markup=kb.as_markup())
        except Exception as e:
            log.error("Не удалось отправить чек админу %s: %s", admin, e)
    await m.answer("Чек получен, проверяем оплату. Как только подтвердим — пришлём ссылку для вступления.")


# ───────────── Админ: решение по оплате ─────────────


@router.callback_query(F.data.regexp(r"^(ok|no):.+"))
async def on_decision(cb: CallbackQuery, bot: Bot) -> None:
    if cb.from_user.id not in RECEIPT_IDS:
        await cb.answer("Нет доступа")
        return
    action, req_id = cb.data.split(":", 1)
    req = requests.get(req_id)
    if not req or req["status"] != "pending":
        await cb.answer("Уже обработано")
        return

    async def mark(text: str) -> None:
        await cb.answer()
        try:
            await cb.message.edit_caption(caption=f"{cb.message.caption or ''}\n\n{text}")
        except Exception:
            pass

    if action == "no":
        req["status"], req["decided_by"] = "rejected", cb.from_user.id
        store.save()
        await mark(f"❌ Отклонено ({full_name(cb.from_user)})")
        await safe_send(bot, req["user_id"], "К сожалению, оплату подтвердить не удалось. "
                        "Проверьте сумму и реквизиты и пришлите чек заново: /start")
        return

    key = req["plan"]
    prev = members.get(str(req["user_id"]))
    was_active = is_active(prev)
    base = prev["expires_at"] if was_active else time.time()
    expires = base + PLAN_DAYS[key] * DAY

    links: list[str] = []
    if not await in_chats(bot, req["user_id"]):
        try:
            links = await invite_links(bot, req["user_id"])
        except Exception as e:
            log.error("Ссылки не созданы: %s", e)
            await cb.answer("Не удалось создать ссылку: бот должен быть админом в чатах", show_alert=True)
            return

    req["status"], req["decided_by"] = "approved", cb.from_user.id
    members[str(req["user_id"])] = {
        "user_id": req["user_id"], "username": req.get("username"), "name": req["name"],
        "plan": key, "expires_at": expires, "reminders": [],
    }
    store.save()
    await mark(f"✅ Подтверждено до {fmt_date(expires)} ({full_name(cb.from_user)})")
    if was_active:
        text = f"Оплата подтверждена, абонемент на офлайн-встречи продлён до {fmt_date(expires)}. Спасибо!"
    else:
        text = f"Оплата подтверждена! Абонемент на офлайн-встречи действует до {fmt_date(expires)}."
    if links:
        text += ("\n\nСсылки для вступления в чат сообщества "
                 "(каждая действует 3 дня и только для одного человека):\n" + "\n".join(links))
    delivered = await safe_send(bot, req["user_id"], text)
    if not delivered and links:
        await safe_send(
            bot, cb.from_user.id,
            f"⚠️ Не удалось написать клиенту {req['name']} (id {req['user_id']}). Перешлите ему ссылки (3 дня):\n" + "\n".join(links),
        )


# ───────────── Админ: команды ─────────────


@router.message(Command("members"), F.from_user.id.in_(ADMIN_IDS))
async def cmd_members(m: Message, bot: Bot) -> None:
    items = sorted(members.values(), key=lambda x: (not is_active(x), x["expires_at"]))
    if not items:
        await m.answer("Участников пока нет.")
        return

    lines = [f"Участников: {len(items)}, с абонементом на встречи: {sum(map(is_active, items))}\n"]
    for n, x in enumerate(items, 1):
        mark = "🟢" if is_active(x) else "⚪️"
        if not await in_chats(bot, x["user_id"]):
            mark += " 🟡 не в чате"
        handle = f" @{x['username']}" if x.get("username") else ""
        if is_active(x):
            term = f"абонемент до {fmt_date(x['expires_at'])}"
        elif x.get("plan") == "manual":
            term = "добавлен вручную, без абонемента"
        else:
            term = f"абонемент закончился {fmt_date(x['expires_at'])}"
        lines.append(f"{n}. {mark} {x['name']}{handle} (id {x['user_id']}) — {term}")
    lines.append("\n🟢 абонемент на встречи активен · ⚪️ без абонемента (в чате остаётся)"
                 "\n🟡 не в чате: /link <id> пришлёт новую ссылку")
    chunk = ""
    for line in lines:  # Telegram ограничивает сообщение 4096 символами
        if len(chunk) + len(line) > 3900:
            await m.answer(chunk)
            chunk = ""
        chunk += line + "\n"
    await m.answer(chunk)


@router.message(Command("link"), F.from_user.id.in_(ADMIN_IDS))
async def cmd_link(m: Message, command: CommandObject, bot: Bot) -> None:
    """/link <id> — выдать оплатившему участнику новые ссылки для вступления."""
    try:
        uid = int((command.args or "").strip())
    except ValueError:
        await m.answer("Формат: /link <id пользователя> (id виден в /members)")
        return
    if str(uid) not in members:
        await m.answer("Этого пользователя нет в списке участников. Сначала оплата или /grant.")
        return
    links = await invite_links(bot, uid)
    text = "Ссылки для вступления (3 дня, одна ссылка на одного человека):\n" + "\n".join(links)
    if await safe_send(bot, uid, text):
        await m.answer("Отправил ссылки клиенту.")
    else:
        await m.answer("Клиенту написать не удалось (не нажимал Start?). Перешлите ссылки сами:\n" + "\n".join(links))


@router.message(Command("grant"), F.from_user.id.in_(ADMIN_IDS))
async def cmd_grant(m: Message, command: CommandObject, bot: Bot) -> None:
    """/grant <id> <дней> — выдать или продлить доступ вручную."""
    try:
        uid, days = (int(x) for x in (command.args or "").split())
        assert 1 <= days <= 400
    except Exception:
        await m.answer("Формат: /grant <id пользователя> <дней>")
        return
    prev = members.get(str(uid))
    was_active = is_active(prev)
    base = prev["expires_at"] if was_active else time.time()
    members[str(uid)] = {
        "user_id": uid, "username": (prev or {}).get("username"), "name": (prev or {}).get("name", f"id {uid}"),
        "plan": (prev or {}).get("plan", "month"), "expires_at": base + days * DAY, "reminders": [],
    }
    store.save()
    text = f"Абонемент для {uid} до {fmt_date(members[str(uid)]['expires_at'])}."
    if not await in_chats(bot, uid):
        text += "\nСсылки (3 дня, одноразовые):\n" + "\n".join(await invite_links(bot, uid))
    await m.answer(text)


# ───────────── Ручное добавление владельцем ─────────────
# Если владелец сам добавил человека в чат (или тот вошёл любым другим путём),
# бот записывает его в участники — без абонемента на встречи.

async def register_joined(bot: Bot, user: User, notify: bool = True) -> bool:
    if user.is_bot or str(user.id) in members or user.id in ADMIN_IDS or user.id in RECEIPT_IDS:
        return False
    now = time.time()
    members[str(user.id)] = {
        "user_id": user.id, "username": user.username, "name": full_name(user),
        "plan": "manual", "expires_at": now, "joined_at": now,
        "reminders": list(REMINDER_DAYS), "expired_notified": True,
    }
    store.save()
    log.info("Добавлен вручную: %s (%s)", full_name(user), user.id)
    for admin in RECEIPT_IDS if notify else []:
        await safe_send(bot, admin, f"👤 В чат добавлен {full_name(user)}"
                        f"{' @' + user.username if user.username else ''} (id {user.id}). "
                        f"Записан в участники без абонемента.\n"
                        f"Дать абонемент на встречи: /grant {user.id} 45")
    return True


@router.chat_member(ChatMemberUpdatedFilter(JOIN_TRANSITION), F.chat.id.in_(CHAT_IDS))
async def on_join(ev: ChatMemberUpdated, bot: Bot) -> None:
    await register_joined(bot, ev.new_chat_member.user)


@router.message(F.new_chat_members, F.chat.id.in_(CHAT_IDS))
async def on_join_message(m: Message, bot: Bot) -> None:
    for user in m.new_chat_members:
        await register_joined(bot, user)


@router.message(Command("add"), F.from_user.id.in_(ADMIN_IDS + RECEIPT_IDS))
async def cmd_add(m: Message, command: CommandObject, bot: Bot) -> None:
    """/add <id> в личке боту или /add ответом на сообщение человека в чате."""
    if m.reply_to_message and m.reply_to_message.from_user:
        user = m.reply_to_message.from_user
    else:
        try:
            uid = int((command.args or "").strip())
            user = (await bot.get_chat_member(CHAT_IDS[0], uid)).user
        except Exception:
            await m.answer("Формат: /add <id> или ответьте /add на сообщение человека в чате.")
            return
    if str(user.id) in members:
        text = f"{full_name(user)} уже в списке участников."
    elif await register_joined(bot, user, notify=False):
        text = f"Добавил {full_name(user)} (id {user.id}) в участники. Абонемент на встречи: /grant {user.id} 45"
    else:
        text = "Этого пользователя не записываю (бот или администратор)."
    if m.chat.type == "private":
        await m.answer(text)
    else:  # в чате не шумим: отвечаем владельцу в личку и убираем команду
        await safe_send(bot, m.from_user.id, text)
        try:
            await m.delete()
        except Exception:
            pass


# Telegram не даёт боту список всех участников чата, поэтому записываем
# тех, кто уже был в чате до бота, когда они что-нибудь напишут.
@router.message(F.chat.id.in_(CHAT_IDS), F.from_user)
async def on_group_message(m: Message, bot: Bot) -> None:
    await register_joined(bot, m.from_user, notify=False)


# ───────────── Истечение срока и напоминания ─────────────


async def sweep(bot: Bot) -> None:
    now = time.time()
    for key, mem in list(members.items()):
        try:
            # Из чата никого не удаляем: платные только офлайн-встречи.
            if mem["expires_at"] <= now:
                if not mem.get("expired_notified"):
                    await safe_send(
                        bot, mem["user_id"],
                        f"Ваш абонемент на офлайн-встречи закончился ({fmt_date(mem['expires_at'])}). "
                        "Вы остаётесь в чате сообщества. Чтобы снова приходить на встречи, продлите абонемент:",
                        reply_markup=await plan_keyboard(),
                    )
                    mem["expired_notified"] = True
                    store.save()
                continue

            left = mem["expires_at"] - now
            sent = mem.setdefault("reminders", [])
            stage = next((d for d in REMINDER_DAYS if left <= d * DAY and d not in sent), None)
            if stage is None:
                continue
            when = "завтра" if stage == 1 else f"через {stage} дня"
            await safe_send(
                bot, mem["user_id"],
                f"⏰ Ваш абонемент на офлайн-встречи заканчивается {when} ({fmt_date(mem['expires_at'])}). "
                "Чтобы продолжать ходить на встречи, продлите его:",
                reply_markup=await plan_keyboard(),
            )
            mem["reminders"] = sorted(set(sent) | {d for d in REMINDER_DAYS if d >= stage})
            store.save()
        except Exception:
            log.exception("Ошибка при обработке участника %s", key)


async def sweep_loop(bot: Bot) -> None:
    while True:
        try:
            await sweep(bot)
        except Exception:
            log.exception("Ошибка sweep")
        await push_snapshot()  # раз в час — на случай, если сайт был недоступен
        await asyncio.sleep(3600)


async def main() -> None:
    bot = Bot(TOKEN)
    dp = Dispatcher()
    dp.include_router(router)
    me = await bot.get_me()
    log.info("Бот @%s запущен", me.username)
    task = asyncio.create_task(sweep_loop(bot))
    try:
        # chat_member нужно запрашивать явно, иначе Telegram не присылает входы в чат
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
