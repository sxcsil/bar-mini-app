import asyncio
import logging
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramNetworkError
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, MenuButtonWebApp, Message, WebAppInfo

from .config import settings
from .db import connect, init_db, upsert_user

router = Router()


def mini_app_keyboard() -> InlineKeyboardMarkup:
    url = f"{settings.mini_app_url}{'&' if '?' in settings.mini_app_url else '?'}v=14"
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть приложение", web_app=WebAppInfo(url=url))]])


@router.message(CommandStart())
async def start(message: Message) -> None:
    if message.from_user.id in settings.admin_ids:
        upsert_user(message.from_user.id, message.from_user.full_name, "admin", message.from_user.username or "")
        await message.answer("Приложение сотрудников заведения. Откройте приложение:", reply_markup=mini_app_keyboard())
        await send_pending_access_requests(message.bot, message.from_user.id)
    else:
        url = f"{settings.mini_app_url}{'&' if '?' in settings.mini_app_url else '?'}v=14"
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть анкету", web_app=WebAppInfo(url=url))]])
        await message.answer("Заполните анкету и выберите роль. Доступ появится после одобрения администратора.", reply_markup=keyboard)


@router.message(Command("help"))
async def help_command(message: Message) -> None:
    await message.answer("/start — открыть приложение\n/recipes — список техкарт\n/admin — меню администратора")


@router.message(Command("recipes"))
async def recipes(message: Message) -> None:
    with connect() as db:
        rows = db.execute("SELECT title, category FROM recipes WHERE is_active = 1 ORDER BY category COLLATE NOCASE, title COLLATE NOCASE, sort_order").fetchall()
    text = "\n".join(f"• {row['title']} — {row['category']}" for row in rows) or "Техкарт пока нет"
    await message.answer(text)


@router.message(Command("admin"))
async def admin(message: Message) -> None:
    if message.from_user.id not in settings.admin_ids:
        await message.answer("Команда доступна только администратору.")
        return
    with connect() as db:
        access_requests = db.execute("SELECT id, telegram_id, full_name, phone, role FROM users WHERE status = 'pending' ORDER BY created_at").fetchall()
        requests = db.execute("SELECT r.id, r.request_date, r.request_end_date, u.full_name FROM day_off_requests r JOIN users u ON u.id = r.user_id WHERE r.status = 'pending' ORDER BY r.created_at").fetchall()
        users = db.execute("SELECT id, full_name FROM users WHERE is_active = 1 ORDER BY full_name").fetchall()
    if not requests:
        await message.answer("Ожидающих заявок на выходной нет.")
    if not access_requests:
        await message.answer("Ожидающих заявок на доступ нет.")
    for request in access_requests:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Одобрить", callback_data=f"access:approved:{request['id']}"), InlineKeyboardButton(text="Отклонить", callback_data=f"access:rejected:{request['id']}")]])
        await message.answer(f"Заявка на доступ\nФИО: {request['full_name']}\nРоль: {request['role']}", reply_markup=keyboard)
    for request in requests:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Одобрить", callback_data=f"dayoff:approved:{request['id']}"), InlineKeyboardButton(text="Отклонить", callback_data=f"dayoff:rejected:{request['id']}")]])
        end_date = request["request_end_date"] or request["request_date"]
        dates = request["request_date"] if end_date == request["request_date"] else f"{request['request_date']} — {end_date}"
        await message.answer(f"Заявка на выходной\nСотрудник: {request['full_name']}\nДаты: {dates}", reply_markup=keyboard)
    if users:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text=f"График: {user['full_name']}", callback_data=f"schedule:{user['id']}")] for user in users])
        await message.answer("Выберите сотрудника, чтобы назначить смену на дату командой:\n/setshift USER_ID YYYY-MM-DD day|night|off", reply_markup=keyboard)


async def send_pending_access_requests(bot: Bot, admin_id: int) -> None:
    with connect() as db:
        requests = db.execute("SELECT id, full_name, phone, role FROM users WHERE status = 'pending' ORDER BY created_at").fetchall()
    for request in requests:
        keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Одобрить", callback_data=f"access:approved:{request['id']}"), InlineKeyboardButton(text="Отклонить", callback_data=f"access:rejected:{request['id']}")]])
        await bot.send_message(admin_id, f"Заявка на доступ\nФИО: {request['full_name']}\nРоль: {request['role']}", reply_markup=keyboard)


@router.callback_query(F.data.startswith("dayoff:"))
async def process_day_off(callback: CallbackQuery) -> None:
    if callback.from_user.id not in settings.admin_ids:
        await callback.answer("Нет доступа", show_alert=True)
        return
    _, status, request_id = callback.data.split(":")
    with connect() as db:
        request = db.execute("SELECT r.*, u.telegram_id FROM day_off_requests r JOIN users u ON u.id = r.user_id WHERE r.id = ?", (int(request_id),)).fetchone()
        if not request or request["status"] != "pending":
            await callback.answer("Заявка уже обработана", show_alert=True)
            return
        db.execute("UPDATE day_off_requests SET status = ?, processed_at = ? WHERE id = ?", (status, __import__("datetime").datetime.utcnow().isoformat(), int(request_id)))
        if status == "approved":
            end_date = request["request_end_date"] or request["request_date"]
            db.execute("DELETE FROM schedules WHERE user_id = ? AND work_date BETWEEN ? AND ?", (request["user_id"], request["request_date"], end_date))
    end_date = request["request_end_date"] or request["request_date"]
    dates = request["request_date"] if end_date == request["request_date"] else f"{request['request_date']} — {end_date}"
    label = "одобрена" if status == "approved" else "отклонена"
    await callback.message.edit_text(f"Заявка на {dates} {label}.")
    if settings.bot_token:
        await callback.bot.send_message(request["telegram_id"], f"Заявка на выходной {dates} {label} администратором.")
    await callback.answer("Готово")


@router.callback_query(F.data.startswith("swap:"))
async def process_shift_swap(callback: CallbackQuery) -> None:
    _, status, request_id = callback.data.split(":")
    if status not in {"approved", "rejected"}:
        await callback.answer("Недопустимое действие", show_alert=True)
        return
    with connect() as db:
        row = db.execute("SELECT r.*, u.telegram_id AS requester_tg, u.full_name AS requester_name, t.telegram_id AS target_tg FROM shift_swap_requests r JOIN users u ON u.id=r.requester_id LEFT JOIN users t ON t.id=r.target_user_id WHERE r.id=?", (int(request_id),)).fetchone()
        if not row or row["status"] != "pending":
            await callback.answer("Заявка уже обработана", show_alert=True)
            return
        if callback.from_user.id != row["target_tg"]:
            await callback.answer("Ответить на обмен может только выбранный сотрудник", show_alert=True)
            return
        if status == "approved":
            shift = db.execute("SELECT shift_type FROM schedules WHERE user_id=? AND work_date=?", (row["requester_id"], row["request_date"])).fetchone()
            if not shift:
                await callback.answer("Эта смена уже отсутствует в графике", show_alert=True)
                return
            db.execute("DELETE FROM schedules WHERE user_id=? AND work_date=?", (row["requester_id"], row["request_date"]))
            db.execute("DELETE FROM shift_hour_confirmations WHERE user_id=? AND work_date=?", (row["requester_id"], row["request_date"]))
            db.execute("INSERT INTO schedules(user_id, work_date, shift_type, created_at) VALUES (?, ?, ?, ?) ON CONFLICT(user_id, work_date) DO UPDATE SET shift_type=excluded.shift_type", (row["target_user_id"], row["request_date"], shift["shift_type"], __import__("datetime").datetime.utcnow().isoformat()))
        db.execute("UPDATE shift_swap_requests SET status=?, processed_at=? WHERE id=?", (status, __import__("datetime").datetime.utcnow().isoformat(), int(request_id)))
    verb = "принята" if status == "approved" else "отклонена"
    await callback.message.edit_text(f"Заявка от {row['requester_name']} на смену {row['request_date']} {verb}.")
    await callback.bot.send_message(row["requester_tg"], f"Сотрудник {callback.from_user.full_name} {verb} предложение по смене на {row['request_date']}.")
    await callback.answer("Готово")


@router.callback_query(F.data.startswith("access:"))
async def process_access(callback: CallbackQuery) -> None:
    if callback.from_user.id not in settings.admin_ids:
        await callback.answer("Нет доступа", show_alert=True)
        return
    _, status, user_id = callback.data.split(":")
    with connect() as db:
        user = db.execute("SELECT * FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if not user:
            await callback.answer("Заявка не найдена", show_alert=True)
            return
        approved = status == "approved"
        db.execute("UPDATE users SET status = ?, is_active = ? WHERE id = ?", ("approved" if approved else "rejected", 1 if approved else 0, int(user_id)))
    await callback.message.edit_text(f"Доступ для {user['full_name']} {'одобрен' if status == 'approved' else 'отклонён'}.")
    await callback.bot.send_message(user["telegram_id"], "Доступ одобрен. Теперь откройте бота и Mini App." if status == "approved" else "Заявка на доступ отклонена.")
    await callback.answer("Готово")


@router.message(Command("setshift"))
async def set_shift(message: Message) -> None:
    if message.from_user.id not in settings.admin_ids:
        await message.answer("Команда доступна только администратору.")
        return
    parts = (message.text or "").split()
    if len(parts) != 4 or parts[3] not in {"day", "night", "off"}:
        await message.answer("Формат: /setshift USER_ID YYYY-MM-DD day|night|off")
        return
    try:
        user_id, work_date = int(parts[1]), parts[2]
        from datetime import date, datetime
        date.fromisoformat(work_date)
    except ValueError:
        await message.answer("Проверьте ID сотрудника и дату в формате YYYY-MM-DD.")
        return
    with connect() as db:
        db.execute("INSERT INTO schedules(user_id, work_date, shift_type, created_at) VALUES (?, ?, ?, ?) ON CONFLICT(user_id, work_date) DO UPDATE SET shift_type=excluded.shift_type", (user_id, work_date, parts[3], datetime.utcnow().isoformat()))
        recipient = db.execute("SELECT telegram_id FROM users WHERE id = ?", (user_id,)).fetchone()
    if recipient:
        await message.bot.send_message(recipient["telegram_id"], f"Расписание обновлено: {work_date} — {parts[3]}.")
    await message.answer("Смена сохранена.")


async def shift_hours_reminder_loop(bot: Bot) -> None:
    timezone = ZoneInfo("Europe/Moscow")
    while True:
        now = datetime.now(timezone)
        if now.hour == 22:
            work_date = now.date().isoformat()
            with connect() as db:
                users = db.execute("SELECT DISTINCT u.id,u.telegram_id,u.full_name FROM schedules s JOIN users u ON u.id=s.user_id LEFT JOIN shift_hour_confirmations h ON h.user_id=s.user_id AND h.work_date=s.work_date AND h.status='approved' LEFT JOIN shift_hour_reminders r ON r.user_id=s.user_id AND r.work_date=s.work_date WHERE s.work_date=? AND s.shift_type != 'off' AND h.id IS NULL AND r.user_id IS NULL AND u.role='waiter' AND u.is_active=1 AND u.status='approved'", (work_date,)).fetchall()
            target = f"{settings.mini_app_url}{'&' if '?' in settings.mini_app_url else '?'}open=hours&date={work_date}"
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Указать часы", web_app=WebAppInfo(url=target))]])
            for user in users:
                try:
                    await bot.send_message(user["telegram_id"], "Заполните, пожалуйста, количество отработанных часов за смену", reply_markup=keyboard)
                    with connect() as db:
                        db.execute("INSERT OR IGNORE INTO shift_hour_reminders(user_id, work_date, sent_at) VALUES (?,?,?)", (user["id"], work_date, datetime.utcnow().isoformat()))
                except Exception:
                    logging.exception("Не удалось отправить напоминание о часах пользователю %s", user["telegram_id"])
        await asyncio.sleep(45)


async def shift_start_reminder_loop(bot: Bot) -> None:
    """Notify employees shortly after midnight about their upcoming shift today."""
    timezone = ZoneInfo("Europe/Moscow")
    while True:
        now = datetime.now(timezone)
        work_date = now.date().isoformat()
        # Run during the first five minutes after midnight; the database key
        # prevents duplicates after restarts or overlapping loop iterations.
        if now.hour == 0 and 1 <= now.minute <= 5:
            with connect() as db:
                users = db.execute(
                    "SELECT DISTINCT u.id,u.telegram_id,u.full_name,s.shift_type "
                    "FROM schedules s JOIN users u ON u.id=s.user_id "
                    "WHERE s.work_date=? AND s.shift_type != 'off' AND u.is_active=1 "
                    "AND u.status='approved' AND u.role IN ('waiter','bartender') AND NOT EXISTS (SELECT 1 FROM shift_start_reminders r "
                    "WHERE r.user_id=u.id AND r.work_date=?)",
                    (work_date, work_date),
                ).fetchall()
            target = f"{settings.mini_app_url}{'&' if '?' in settings.mini_app_url else '?'}open=schedule"
            keyboard = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть график", web_app=WebAppInfo(url=target))]])
            for user in users:
                try:
                    await bot.send_message(user["telegram_id"], f"Напоминание: сегодня, {datetime.now(timezone).strftime('%d.%m.%Y')}, у вас смена.", reply_markup=keyboard)
                    with connect() as db:
                        db.execute("INSERT OR IGNORE INTO shift_start_reminders(user_id, work_date, sent_at) VALUES (?,?,?)", (user["id"], work_date, datetime.utcnow().isoformat()))
                except Exception:
                    logging.exception("Не удалось отправить напоминание о смене сотруднику %s", user["id"])
        await asyncio.sleep(30)


async def reservation_digest_loop(bot: Bot) -> None:
    """Send the daily reservation list at 11:00 MSK and unpin it at midnight."""
    timezone = ZoneInfo("Europe/Moscow")
    while True:
        now = datetime.now(timezone)
        today = now.date().isoformat()
        with connect() as db:
            expired = db.execute("SELECT d.user_id,d.message_id,u.telegram_id FROM reservation_digest_messages d JOIN users u ON u.id=d.user_id WHERE d.is_pinned=1 AND (d.digest_date < ? OR u.role NOT IN ('admin','waiter'))", (today,)).fetchall()
        for item in expired:
            try:
                await bot.unpin_chat_message(chat_id=item["telegram_id"], message_id=item["message_id"])
                with connect() as db:
                    db.execute("UPDATE reservation_digest_messages SET is_pinned=0 WHERE user_id=? AND digest_date < ?", (item["user_id"], today))
            except Exception:
                logging.exception("Не удалось открепить ежедневный список броней в чате %s", item["user_id"])

        if (now.hour, now.minute) >= (11, 0):
            with connect() as db:
                recipients = db.execute("SELECT u.id,u.telegram_id FROM users u WHERE u.is_active=1 AND u.status='approved' AND u.role IN ('admin','waiter') AND NOT EXISTS (SELECT 1 FROM reservation_digest_messages d WHERE d.user_id=u.id AND d.digest_date=?) ORDER BY u.id", (today,)).fetchall()
                bookings = db.execute("SELECT reservation_time,guest_name,guest_count,phone,table_name,service_fee,birthday_discount FROM reservations WHERE reservation_date=? ORDER BY reservation_time,id", (today,)).fetchall()
            if bookings:
                details = []
                for booking in bookings:
                    line = f"• {booking['reservation_time']} — {booking['guest_name']}"
                    if booking["guest_count"] is not None:
                        line += f", {booking['guest_count']} чел."
                    if booking["table_name"]:
                        line += f", стол {booking['table_name']}"
                    if booking["phone"]:
                        line += f", тел. {booking['phone']}"
                    if booking["service_fee"]:
                        line += ", сервисный сбор 10%"
                    if booking["birthday_discount"]:
                        line += ", скидка на день рождения 10%"
                    details.append(line)
                text = f"Брони на сегодня, {now.strftime('%d.%m.%Y')}:\n\n" + "\n".join(details)
            else:
                text = f"На сегодня, {now.strftime('%d.%m.%Y')}, броней нет."
            for user in recipients:
                try:
                    sent = await bot.send_message(user["telegram_id"], text)
                    with connect() as db:
                        db.execute("INSERT OR IGNORE INTO reservation_digest_messages(user_id,digest_date,message_id,is_pinned,sent_at) VALUES (?,?,?,0,?)", (user["id"], today, sent.message_id, datetime.utcnow().isoformat()))
                    try:
                        await bot.pin_chat_message(chat_id=user["telegram_id"], message_id=sent.message_id, disable_notification=True)
                        with connect() as db:
                            db.execute("UPDATE reservation_digest_messages SET is_pinned=1 WHERE user_id=? AND digest_date=?", (user["id"], today))
                    except Exception:
                        logging.exception("Ежедневный список броней отправлен, но не закреплён в чате %s", user["telegram_id"])
                except Exception:
                    logging.exception("Не удалось отправить список броней пользователю %s за %s", user["telegram_id"], today)
        await asyncio.sleep(45)


async def reservation_reminder_loop(bot: Bot) -> None:
    """Send each active employee a private reminder one hour before a booking."""
    timezone = ZoneInfo("Europe/Moscow")
    while True:
        now = datetime.now(timezone)
        cutoff = now + timedelta(hours=1)
        with connect() as db:
            bookings = db.execute(
                "SELECT r.* FROM reservations r "
                "ORDER BY r.reservation_date,r.reservation_time,r.id"
            ).fetchall()
        for booking in bookings:
            try:
                starts_at = datetime.combine(
                    date.fromisoformat(booking["reservation_date"]),
                    time.fromisoformat(booking["reservation_time"]),
                    tzinfo=timezone,
                )
            except ValueError:
                logging.exception("Некорректные дата или время брони %s", booking["id"])
                continue
            # If the bot was restarted during the reminder window, deliver as soon
            # as possible. Do not send after the booking has already started.
            if not now < starts_at <= cutoff:
                continue
            with connect() as db:
                recipients = db.execute(
                    "SELECT u.id,u.telegram_id FROM users u WHERE u.is_active=1 "
                    "AND u.status='approved' AND u.role IN ('admin','waiter') AND NOT EXISTS ("
                    "SELECT 1 FROM reservation_reminder_deliveries d "
                    "WHERE d.reservation_id=? AND d.user_id=u.id) ORDER BY u.id",
                    (booking["id"],),
                ).fetchall()
            text = (
                f"Напоминание о брони на {starts_at.strftime('%d.%m.%Y')} "
                f"в {starts_at.strftime('%H:%M')}\n"
                f"Имя: {booking['guest_name']}"
            )
            if booking["guest_count"] is not None:
                text += f"\nГостей: {booking['guest_count']}"
            if booking["phone"]:
                text += f"\nТелефон: {booking['phone']}"
            if booking["table_name"]:
                text += f"\nСтол: {booking['table_name']}"
            if booking["service_fee"]:
                text += "\nСервисный сбор 10%"
            if booking["birthday_discount"]:
                text += "\nСкидка на день рождения 10%"
            for user in recipients:
                try:
                    await bot.send_message(user["telegram_id"], text)
                    with connect() as db:
                        db.execute(
                            "INSERT OR IGNORE INTO reservation_reminder_deliveries "
                            "(reservation_id,user_id,sent_at) VALUES (?,?,?)",
                            (booking["id"], user["id"], datetime.utcnow().isoformat()),
                        )
                except Exception:
                    logging.exception(
                        "Не удалось отправить напоминание о брони %s сотруднику %s",
                        booking["id"], user["id"],
                    )
        await asyncio.sleep(30)


async def run_bot() -> None:
    if not settings.bot_token:
        logging.warning("BOT_TOKEN is empty; Telegram bot is disabled")
        return
    init_db()
    while True:
        session = AiohttpSession(proxy=settings.bot_proxy) if settings.bot_proxy else AiohttpSession()
        bot = Bot(settings.bot_token, session=session)
        dp = Dispatcher()
        dp.include_router(router)
        try:
            menu_url = f"{settings.mini_app_url}{'&' if '?' in settings.mini_app_url else '?'}v=14"
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Приложение", web_app=WebAppInfo(url=menu_url)))
            logging.info("Telegram menu button updated: %s", menu_url)
            reminder_task = asyncio.create_task(shift_hours_reminder_loop(bot))
            shift_start_task = asyncio.create_task(shift_start_reminder_loop(bot))
            reservation_task = asyncio.create_task(reservation_digest_loop(bot))
            booking_reminder_task = asyncio.create_task(reservation_reminder_loop(bot))
            try:
                await dp.start_polling(bot)
            finally:
                reminder_task.cancel()
                shift_start_task.cancel()
                reservation_task.cancel()
                booking_reminder_task.cancel()
                await asyncio.gather(reminder_task, shift_start_task, reservation_task, booking_reminder_task, return_exceptions=True)
            return
        except TelegramNetworkError as exc:
            logging.error("Telegram недоступен: %s. Повтор через 10 секунд.", exc)
            await asyncio.sleep(10)
        except Exception:
            logging.exception("Ошибка Telegram-бота. Повтор через 10 секунд.")
            await asyncio.sleep(10)
        finally:
            await bot.session.close()
