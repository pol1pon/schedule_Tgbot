import asyncio
import html
import logging
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from config import Config, load_config
from parser import (
    ScheduleClient,
    ScheduleTarget,
    WeekSchedule,
    compute_lessons_hash,
    format_day_schedule,
    format_schedule_diff,
    format_week_schedule,
)
from storage import Storage, UserSubscription

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("schedule_bot")

PAGE_SIZE = 8
CACHE_TTL_SECONDS = 1800  # 30 minutes


class SetupState(StatesGroup):
    choosing_target = State()


class TargetCache:
    def __init__(self, client: ScheduleClient) -> None:
        self.client = client
        self._data: dict[str, tuple[float, list[ScheduleTarget]]] = {}

    async def get(self, category: str) -> list[ScheduleTarget]:
        now = time.monotonic()
        cached = self._data.get(category)
        if cached and (now - cached[0]) < CACHE_TTL_SECONDS:
            return cached[1]
        targets = await self.client.get_targets(category)
        self._data[category] = (now, targets)
        return targets


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="📅 Расписание на сегодня"),
                KeyboardButton(text="📅 Расписание на следующий день"),
            ],
            [
                KeyboardButton(text="📆 Расписание на неделю"),
            ],
            [
                KeyboardButton(text="🔄 Сменить группу / категорию"),
                KeyboardButton(text="🔔 Уведомления"),
            ],
        ],
        resize_keyboard=True,
    )


def get_next_study_date(today: date) -> date:
    """Return the next day's date, skipping Sunday to Monday on Saturday."""
    if today.weekday() == 5:  # Saturday -> Monday
        return today + timedelta(days=2)
    return today + timedelta(days=1)


def category_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="🎓 Студент (выбрать группу)",
                    callback_data="cat:groups",
                )
            ],
            [
                InlineKeyboardButton(
                    text="👨‍🏫 Преподаватель",
                    callback_data="cat:teachers",
                )
            ],
        ]
    )


def targets_keyboard(
    category: str,
    targets: list[ScheduleTarget],
    page: int = 0,
) -> InlineKeyboardMarkup:
    total_pages = max(1, (len(targets) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * PAGE_SIZE
    chunk = targets[start : start + PAGE_SIZE]

    rows: list[list[InlineKeyboardButton]] = []
    for item in chunk:
        label = item.name if len(item.name) <= 45 else item.name[:42] + "..."
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"pick:{category}:{item.id}",
                )
            ]
        )

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(
                    text="⬅️ Назад",
                    callback_data=f"page:{category}:{page - 1}",
                )
            )
        nav_row.append(
            InlineKeyboardButton(
                text=f"{page + 1}/{total_pages}",
                callback_data="noop",
            )
        )
        if page < total_pages - 1:
            nav_row.append(
                InlineKeyboardButton(
                    text="Вперёд ➡️",
                    callback_data=f"page:{category}:{page + 1}",
                )
            )
        rows.append(nav_row)

    rows.append(
        [
            InlineKeyboardButton(
                text="🔙 К выбору категории",
                callback_data="back_to_cat",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def send_chunks(bot: Bot, chat_id: int, chunks: list[str]) -> None:
    for chunk in chunks:
        await bot.send_message(chat_id=chat_id, text=chunk)


def build_router(
    config: Config,
    storage: Storage,
    client: ScheduleClient,
    cache: TargetCache,
) -> Router:
    router = Router()
    tz = ZoneInfo(config.timezone)

    @router.message(CommandStart())
    async def cmd_start(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            "👋 Привет! Я бот расписания.\n\n"
            "Выберите вашу категорию, чтобы настроить отслеживание:",
            reply_markup=category_keyboard(),
        )

    @router.message(F.text == "🔄 Сменить группу / категорию")
    async def change_target(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer(
            "Выберите категорию:",
            reply_markup=category_keyboard(),
        )

    @router.callback_query(F.data == "back_to_cat")
    async def cb_back_to_cat(callback: CallbackQuery, state: FSMContext) -> None:
        await state.clear()
        await callback.message.edit_text(
            "Выберите категорию:",
            reply_markup=category_keyboard(),
        )
        await callback.answer()

    @router.callback_query(F.data == "noop")
    async def cb_noop(callback: CallbackQuery) -> None:
        await callback.answer()

    @router.callback_query(F.data.startswith("cat:"))
    async def cb_category(callback: CallbackQuery, state: FSMContext) -> None:
        category = callback.data.split(":", 1)[1]
        await callback.answer("Загружаю список...")
        try:
            targets = await cache.get(category)
        except Exception as exc:
            logger.exception("Ошибка загрузки списка %s", category)
            await callback.message.edit_text(
                f"Не удалось загрузить список ({exc}). Попробуйте позже."
            )
            return

        if not targets:
            await callback.message.edit_text("Список пуст.")
            return

        await state.set_state(SetupState.choosing_target)
        await state.update_data(category=category, query="")

        title = "группу" if category == "groups" else "преподавателя"
        await callback.message.edit_text(
            f"Выберите {title} из списка ниже или отправьте часть названия сообщением для поиска:",
            reply_markup=targets_keyboard(category, targets, page=0),
        )

    @router.callback_query(F.data.startswith("page:"))
    async def cb_page(callback: CallbackQuery, state: FSMContext) -> None:
        _, category, page_str = callback.data.split(":", 2)
        page = int(page_str)
        data = await state.get_data()
        query = (data.get("query") or "").lower()

        targets = await cache.get(category)
        if query:
            targets = [t for t in targets if query in t.name.lower()]

        await callback.message.edit_reply_markup(
            reply_markup=targets_keyboard(category, targets, page=page)
        )
        await callback.answer()

    @router.message(SetupState.choosing_target)
    async def filter_targets(message: Message, state: FSMContext) -> None:
        if not message.text:
            return
        data = await state.get_data()
        category = data.get("category")
        if not category:
            await state.clear()
            return

        query = message.text.strip().lower()
        targets = await cache.get(category)
        filtered = [t for t in targets if query in t.name.lower()]

        if not filtered:
            await message.answer(
                "Ничего не найдено. Попробуйте другой запрос или выберите из полного списка:",
                reply_markup=targets_keyboard(category, targets, page=0),
            )
            await state.update_data(query="")
            return

        await state.update_data(query=query)
        await message.answer(
            f"Найдено: {len(filtered)}. Выберите нужный вариант:",
            reply_markup=targets_keyboard(category, filtered, page=0),
        )

    @router.callback_query(F.data.startswith("pick:"))
    async def cb_pick_target(callback: CallbackQuery, state: FSMContext) -> None:
        _, category, target_id_str = callback.data.split(":", 2)
        target_id = int(target_id_str)
        await callback.answer("Сохраняю выбор...")

        targets = await cache.get(category)
        target = next((t for t in targets if t.id == target_id), None)
        target_name = target.name if target else f"#{target_id}"

        today = datetime.now(tz).date()
        last_hash = None
        last_week_start = None
        next_week_hash = None
        next_week_start = None
        try:
            schedule = await client.get_week_schedule(category, target_id, today)
            last_hash = schedule.content_hash
            last_week_start = schedule.start_date
            target_name = schedule.target_name
            storage.save_snapshot(category, target_id, schedule.start_date, schedule.lessons)
        except Exception:
            logger.exception("Не удалось сразу получить расписание при выборе")

        try:
            next_schedule = await client.get_week_schedule(
                category, target_id, today + timedelta(days=7)
            )
            next_week_hash = next_schedule.content_hash
            next_week_start = next_schedule.start_date
            storage.save_snapshot(
                category, target_id, next_schedule.start_date, next_schedule.lessons
            )
        except Exception:
            logger.exception("Не удалось сразу получить расписание на следующую неделю")

        storage.upsert_user(
            user_id=callback.from_user.id,
            category=category,
            target_id=target_id,
            target_name=target_name,
            last_hash=last_hash,
            last_week_start=last_week_start,
            next_week_hash=next_week_hash,
            next_week_start=next_week_start,
        )
        await state.clear()

        role_label = "группа" if category == "groups" else "преподаватель"
        await callback.message.edit_text(
            f"✅ Выбрано ({role_label}): <b>{html.escape(target_name)}</b>\n\n"
            "Теперь я буду присылать вам расписание каждую неделю, а также сразу сообщу, если оно обновится."
        )
        await callback.message.answer(
            "Используйте кнопки ниже для быстрого просмотра:",
            reply_markup=main_menu_keyboard(),
        )

    async def _send_day_schedule(message: Message, target_date: date, today: date) -> None:
        sub = storage.get_user(message.from_user.id)
        if not sub:
            await message.answer(
                "Сначала выберите категорию и группу/преподавателя:",
                reply_markup=category_keyboard(),
            )
            return

        try:
            schedule = await client.get_week_schedule(sub.category, sub.target_id, target_date)
            text = format_day_schedule(schedule, target_date, today=today)
            await message.answer(text, reply_markup=main_menu_keyboard())
        except Exception as exc:
            logger.exception("Ошибка получения расписания на %s", target_date.isoformat())
            await message.answer(f"Не удалось получить расписание: {exc}")

    @router.message(F.text == "📅 Расписание на сегодня")
    async def show_today(message: Message) -> None:
        today = datetime.now(tz).date()
        await _send_day_schedule(message, today, today)

    @router.message(F.text == "📅 Расписание на следующий день")
    async def show_next_day(message: Message) -> None:
        today = datetime.now(tz).date()
        target_date = get_next_study_date(today)
        await _send_day_schedule(message, target_date, today)

    @router.message(F.text == "📆 Расписание на неделю")
    async def show_week(message: Message) -> None:
        sub = storage.get_user(message.from_user.id)
        if not sub:
            await message.answer(
                "Сначала выберите категорию и группу/преподавателя:",
                reply_markup=category_keyboard(),
            )
            return

        today = datetime.now(tz).date()
        try:
            schedule = await client.get_week_schedule(sub.category, sub.target_id, today)
            chunks = format_week_schedule(schedule, today=today)
            await send_chunks(message.bot, message.chat.id, chunks)
        except Exception as exc:
            logger.exception("Ошибка получения расписания на неделю")
            await message.answer(f"Не удалось получить расписание: {exc}")

    @router.message(F.text == "🔔 Уведомления")
    async def toggle_notifications(message: Message) -> None:
        sub = storage.get_user(message.from_user.id)
        if not sub:
            await message.answer(
                "Сначала выберите категорию и группу/преподавателя:",
                reply_markup=category_keyboard(),
            )
            return

        new_state = not sub.notifications_enabled
        storage.set_notifications(sub.user_id, new_state)
        status_text = "включены 🔔" if new_state else "выключены 🔕"
        await message.answer(
            f"Еженедельная рассылка и уведомления об обновлениях {status_text}.",
            reply_markup=main_menu_keyboard(),
        )

    return router


async def _fetch_grouped_schedules(
    subs: list[UserSubscription],
    client: ScheduleClient,
    tz: ZoneInfo,
    offset_days: int = 0,
) -> dict[tuple[str, int], WeekSchedule]:
    target_date = datetime.now(tz).date() + timedelta(days=offset_days)
    unique_keys = {(s.category, s.target_id) for s in subs}
    results: dict[tuple[str, int], WeekSchedule] = {}
    for category, target_id in unique_keys:
        try:
            results[(category, target_id)] = await client.get_week_schedule(
                category, target_id, target_date
            )
        except Exception:
            logger.exception("Ошибка при опросе расписания %s/%s", category, target_id)
    return results


async def _send_schedule_notifications(
    bot: Bot,
    storage: Storage,
    user_ids: list[int],
    chunks: list[str],
) -> None:
    for uid in user_ids:
        try:
            await send_chunks(bot, uid, chunks)
        except TelegramForbiddenError:
            storage.set_notifications(uid, False)
        except Exception:
            logger.exception("Не удалось отправить обновление пользователю %s", uid)


async def check_updates_job(
    bot: Bot,
    storage: Storage,
    client: ScheduleClient,
    config: Config,
) -> None:
    subs = storage.get_active_subscriptions()
    if not subs:
        return

    tz = ZoneInfo(config.timezone)
    schedules = await _fetch_grouped_schedules(subs, client, tz)

    for (category, target_id), schedule in schedules.items():
        group_subs = [
            s for s in subs if s.category == category and s.target_id == target_id
        ]
        changed_users: list[int] = []
        for sub in group_subs:
            if (
                sub.last_week_start == schedule.start_date
                and sub.last_hash is not None
                and sub.last_hash != schedule.content_hash
            ):
                changed_users.append(sub.user_id)

        if changed_users:
            today = datetime.now(tz).date()
            old_lessons = storage.get_snapshot(category, target_id, schedule.start_date)
            if old_lessons is not None:
                chunks = format_schedule_diff(
                    old_lessons,
                    schedule,
                    title_prefix="🔔 Расписание обновилось!",
                    today=today,
                )
            else:
                chunks = format_week_schedule(
                    schedule, title_prefix="🔔 Расписание обновилось!", today=today
                )
            await _send_schedule_notifications(bot, storage, changed_users, chunks)

        storage.save_snapshot(
            category, target_id, schedule.start_date, schedule.lessons
        )
        storage.update_target_hash(
            category, target_id, schedule.content_hash, schedule.start_date
        )

    next_schedules = await _fetch_grouped_schedules(subs, client, tz, offset_days=7)
    empty_hash = compute_lessons_hash([])

    for (category, target_id), next_schedule in next_schedules.items():
        group_subs = [
            s for s in subs if s.category == category and s.target_id == target_id
        ]
        published_users: list[int] = []
        updated_users: list[int] = []
        for sub in group_subs:
            if sub.next_week_start is None:
                continue
            if sub.next_week_start != next_schedule.start_date:
                if next_schedule.lessons:
                    published_users.append(sub.user_id)
            elif (
                sub.next_week_hash is not None
                and sub.next_week_hash != next_schedule.content_hash
                and next_schedule.lessons
            ):
                if sub.next_week_hash == empty_hash:
                    published_users.append(sub.user_id)
                else:
                    updated_users.append(sub.user_id)

        if published_users:
            chunks = format_week_schedule(
                next_schedule,
                title_prefix="🆕 Появилось расписание на следующую неделю!",
            )
            await _send_schedule_notifications(bot, storage, published_users, chunks)

        if updated_users:
            old_next_lessons = storage.get_snapshot(
                category, target_id, next_schedule.start_date
            )
            if old_next_lessons is not None:
                chunks = format_schedule_diff(
                    old_next_lessons,
                    next_schedule,
                    title_prefix="🔔 Расписание на следующую неделю обновилось!",
                )
            else:
                chunks = format_week_schedule(
                    next_schedule,
                    title_prefix="🔔 Расписание на следующую неделю обновилось!",
                )
            await _send_schedule_notifications(bot, storage, updated_users, chunks)

        storage.save_snapshot(
            category, target_id, next_schedule.start_date, next_schedule.lessons
        )
        storage.update_next_week_hash(
            category, target_id, next_schedule.content_hash, next_schedule.start_date
        )


async def weekly_schedule_job(
    bot: Bot,
    storage: Storage,
    client: ScheduleClient,
    config: Config,
) -> None:
    subs = storage.get_active_subscriptions()
    if not subs:
        return

    tz = ZoneInfo(config.timezone)
    schedules = await _fetch_grouped_schedules(subs, client, tz)

    today = datetime.now(tz).date()
    for (category, target_id), schedule in schedules.items():
        chunks = format_week_schedule(
            schedule, title_prefix="📆 Еженедельное расписание", today=today
        )
        group_subs = [
            s for s in subs if s.category == category and s.target_id == target_id
        ]
        for sub in group_subs:
            try:
                await send_chunks(bot, sub.user_id, chunks)
            except TelegramForbiddenError:
                storage.set_notifications(sub.user_id, False)
            except Exception:
                logger.exception(
                    "Не удалось отправить еженедельное расписание пользователю %s",
                    sub.user_id,
                )

        storage.update_target_hash(
            category, target_id, schedule.content_hash, schedule.start_date
        )


def get_build_id(build_id_path: str = ".build_id") -> str | None:
    env_build_id = os.getenv("BUILD_ID", "").strip()
    if env_build_id:
        return env_build_id
    path = Path(build_id_path)
    if path.is_file():
        text = path.read_text(encoding="utf-8").strip()
        return text or None
    return None


async def notify_build_update(
    bot: Bot,
    storage: Storage,
    config: Config,
    build_id: str | None,
) -> None:
    if not build_id:
        return

    prev_build_id = storage.get_meta("last_build_id")
    storage.set_meta("last_build_id", build_id)

    if prev_build_id is None or prev_build_id == build_id:
        return

    if config.admin_chat_id is not None:
        recipients = [config.admin_chat_id]
    else:
        recipients = [s.user_id for s in storage.get_active_subscriptions()]

    if not recipients:
        return

    text = (
        "🚀 <b>Бот обновлён и перезапущен!</b>\n"
        f"Сборка: <code>{html.escape(build_id)}</code>"
    )
    await _send_schedule_notifications(bot, storage, recipients, [text])


async def main() -> None:
    config = load_config()
    storage = Storage(config.db_path)
    client = ScheduleClient(config.schedule_url)
    cache = TargetCache(client)

    bot = Bot(
        token=config.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.include_router(build_router(config, storage, client, cache))

    await notify_build_update(bot, storage, config, get_build_id())

    scheduler = AsyncIOScheduler(timezone=ZoneInfo(config.timezone))
    scheduler.add_job(
        check_updates_job,
        trigger=IntervalTrigger(minutes=config.check_interval_minutes),
        args=[bot, storage, client, config],
        id="check_updates",
        replace_existing=True,
    )
    scheduler.add_job(
        weekly_schedule_job,
        trigger=CronTrigger(
            day_of_week=config.weekly_day,
            hour=config.weekly_hour,
            minute=config.weekly_minute,
            timezone=ZoneInfo(config.timezone),
        ),
        args=[bot, storage, client, config],
        id="weekly_schedule",
        replace_existing=True,
    )
    scheduler.start()
    logger.info("Бот запущен")

    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
