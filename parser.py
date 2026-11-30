import hashlib
import html
import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

import aiohttp

NUXT_DATA_RE = re.compile(
    r'<script[^>]*id="__NUXT_DATA__"[^>]*>(.*?)</script>',
    re.DOTALL,
)

WEEKDAYS_RU = {
    0: "Понедельник",
    1: "Вторник",
    2: "Среда",
    3: "Четверг",
    4: "Пятница",
    5: "Суббота",
    6: "Воскресенье",
}


@dataclass(frozen=True)
class ScheduleTarget:
    id: int
    name: str


@dataclass(frozen=True)
class WeekSchedule:
    category: str  # "groups" | "teachers"
    target_id: int
    target_name: str
    start_date: str
    end_date: str
    published_date: str
    lessons: list[dict[str, Any]]
    content_hash: str


def decode_nuxt_data(raw_json: str) -> dict[str, Any]:
    """Decode Nuxt 3 devalue-serialized __NUXT_DATA__ payload."""
    data = json.loads(raw_json)
    if not isinstance(data, list) or not data:
        raise ValueError("Некорректный формат __NUXT_DATA__")

    cache: dict[int, Any] = {}
    visiting: set[int] = set()

    def resolve(idx: int) -> Any:
        if not isinstance(idx, int) or idx < 0 or idx >= len(data):
            return idx
        if idx in cache:
            return cache[idx]
        if idx in visiting:
            return None

        visiting.add(idx)
        val = data[idx]

        if isinstance(val, list):
            if (
                len(val) >= 2
                and isinstance(val[0], str)
                and val[0] in ("Reactive", "ShallowReactive", "Ref", "ShallowRef")
                and isinstance(val[1], int)
            ):
                res = resolve(val[1])
            elif len(val) >= 1 and val[0] == "Set":
                res = [resolve(x) for x in val[1:]]
            else:
                res = [resolve(x) for x in val]
        elif isinstance(val, dict):
            res = {k: resolve(v) for k, v in val.items()}
        else:
            res = val

        visiting.remove(idx)
        cache[idx] = res
        return res

    root = resolve(0)
    if not isinstance(root, dict):
        raise ValueError("Корневой объект __NUXT_DATA__ не является словарём")
    return root


def extract_nuxt_root(page_html: str) -> dict[str, Any]:
    match = NUXT_DATA_RE.search(page_html)
    if not match:
        raise ValueError("Не найден блок __NUXT_DATA__ на странице расписания")
    return decode_nuxt_data(match.group(1))


def compute_lessons_hash(lessons: list[dict[str, Any]]) -> str:
    """Compute a deterministic hash of normalized lessons for change detection."""
    normalized = []
    for lesson in lessons:
        normalized.append(
            {
                "date": lesson.get("date"),
                "lessonNumber": lesson.get("lessonNumber"),
                "startTime": lesson.get("startTime"),
                "endTime": lesson.get("endTime"),
                "subject": (lesson.get("subject") or {}).get("name"),
                "cabinet": (lesson.get("cabinet") or {}).get("name"),
                "teachers": sorted(
                    t.get("fio", "") for t in (lesson.get("teachers") or [])
                ),
                "groups": sorted(
                    (g.get("group") or {}).get("name", "")
                    for g in (lesson.get("unionGroups") or [])
                ),
                "subgroups": sorted(
                    str(g.get("subgroup") or "")
                    for g in (lesson.get("unionGroups") or [])
                ),
                "replacementType": lesson.get("replacementType"),
            }
        )
    normalized.sort(
        key=lambda x: (
            str(x.get("date") or ""),
            int(x.get("lessonNumber") or 0),
            str(x.get("subject") or ""),
        )
    )
    payload = json.dumps(normalized, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ScheduleClient:
    def __init__(self, base_url: str, timeout_seconds: int = 20) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)

    async def _fetch_html(self, url: str) -> str:
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            async with session.get(url) as resp:
                resp.raise_for_status()
                return await resp.text()

    async def get_targets(self, category: str) -> list[ScheduleTarget]:
        """Fetch list of groups ('groups') or teachers ('teachers')."""
        if category not in ("groups", "teachers"):
            raise ValueError(f"Неизвестная категория: {category}")

        page_html = await self._fetch_html(f"{self.base_url}/{category}")
        root = extract_nuxt_root(page_html)
        pinia = root.get("pinia") or {}

        if category == "groups":
            raw_items = (pinia.get("groups") or {}).get("groups") or []
            targets = [
                ScheduleTarget(id=int(item["id"]), name=str(item["name"]).strip())
                for item in raw_items
                if item and "id" in item and "name" in item
            ]
        else:
            raw_items = (pinia.get("teachers") or {}).get("teachers") or []
            targets = [
                ScheduleTarget(id=int(item["id"]), name=str(item["fio"]).strip())
                for item in raw_items
                if item and "id" in item and "fio" in item
            ]

        targets.sort(key=lambda t: t.name.lower())
        return targets

    async def get_week_schedule(
        self,
        category: str,
        target_id: int,
        target_date: date | None = None,
    ) -> WeekSchedule:
        """Fetch weekly schedule for a group or teacher."""
        if category not in ("groups", "teachers"):
            raise ValueError(f"Неизвестная категория: {category}")

        url = f"{self.base_url}/{category}/{target_id}"
        if target_date is not None:
            url = f"{url}?date={target_date.isoformat()}"

        page_html = await self._fetch_html(url)
        root = extract_nuxt_root(page_html)
        pinia = root.get("pinia") or {}

        pub_app = (
            (pinia.get("publication") or {})
            .get("publication", {})
            .get("application", {})
        )
        published_date = str(pub_app.get("publishedDate") or "")

        if category == "groups":
            data = (pinia.get("group-lessons") or {}).get("data") or {}
            target_obj = data.get("group") or {}
            target_name = str(target_obj.get("name") or f"Группа #{target_id}")
        else:
            data = (pinia.get("teacher-lessons") or {}).get("data") or {}
            target_obj = data.get("teacher") or {}
            target_name = str(target_obj.get("fio") or f"Преподаватель #{target_id}")

        lessons = data.get("lessons") or []
        start_date = str(data.get("startDate") or "")
        end_date = str(data.get("endDate") or "")

        return WeekSchedule(
            category=category,
            target_id=target_id,
            target_name=target_name,
            start_date=start_date,
            end_date=end_date,
            published_date=published_date,
            lessons=lessons,
            content_hash=compute_lessons_hash(lessons),
        )


_NUMBER_EMOJIS = {
    "0": "0️⃣",
    "1": "1️⃣",
    "2": "2️⃣",
    "3": "3️⃣",
    "4": "4️⃣",
    "5": "5️⃣",
    "6": "6️⃣",
    "7": "7️⃣",
    "8": "8️⃣",
    "9": "9️⃣",
}


def _format_lesson_number(num: Any) -> str:
    num_str = str(num) if num is not None else "?"
    return _NUMBER_EMOJIS.get(num_str, f"<b>{html.escape(num_str)}.</b>")


def _format_role_header(category: str, target_name: str) -> str:
    if category == "groups":
        return f"🎓 Группа: <b>{html.escape(target_name)}</b>"
    return f"👨‍🏫 Преподаватель: <b>{html.escape(target_name)}</b>"


def _format_date_ru(date_str: str, today: date | None = None) -> str:
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").date()
        weekday = WEEKDAYS_RU.get(dt.weekday(), "")
        today_suffix = " (сегодня)" if today is not None and dt == today else ""
        return f"{weekday}{today_suffix} · {dt.strftime('%d.%m.%Y')}"
    except ValueError:
        return date_str


def _is_async_lesson(lesson: dict[str, Any]) -> bool:
    if lesson.get("isAsync") or lesson.get("async"):
        return True
    type_lesson = lesson.get("typeLesson")
    type_lesson_name = (
        type_lesson.get("name") if isinstance(type_lesson, dict) else type_lesson
    )
    cabinet_name = (lesson.get("cabinet") or {}).get("name")
    subject_name = (lesson.get("subject") or {}).get("name")
    candidates = (
        type_lesson_name,
        lesson.get("lessonType"),
        lesson.get("type"),
        lesson.get("format"),
        lesson.get("comment"),
        lesson.get("note"),
        cabinet_name,
        subject_name,
    )
    for val in candidates:
        if val and ("асинхр" in str(val).lower() or "async" in str(val).lower()):
            return True
    return False


_LESSON_SEPARATOR = "------------"
_DAY_SEPARATOR = "━━━━━━━━━━━━━━"


def _lesson_header(lesson: dict[str, Any]) -> str:
    num_badge = _format_lesson_number(lesson.get("lessonNumber", "?"))
    start = str(lesson.get("startTime") or "").strip()
    end = str(lesson.get("endTime") or "").strip()
    time_part = f" <code>{html.escape(start)}–{html.escape(end)}</code>" if start and end else ""
    return f"{num_badge}{time_part}"


def _format_lesson(
    lesson: dict[str, Any],
    category: str,
    extra_badge: str = "",
) -> str:
    subject = html.escape(str((lesson.get("subject") or {}).get("name") or "Без названия"))
    cabinet = (lesson.get("cabinet") or {}).get("name")
    is_async = _is_async_lesson(lesson)

    replacement = lesson.get("replacementType")
    repl_badge = (
        " 🔄 <i>(замена)</i>"
        if replacement and str(replacement).lower() != "none"
        else ""
    )
    async_badge = " <i>(асинхрон)</i>" if is_async else ""

    lines = [
        f"{_lesson_header(lesson)}{extra_badge}{repl_badge}",
        f"<b>{subject}</b>{async_badge}",
    ]

    details: list[str] = []
    if category == "groups":
        teachers = [
            html.escape(str(t.get("fio")))
            for t in (lesson.get("teachers") or [])
            if t and t.get("fio")
        ]
        if teachers:
            details.append(", ".join(teachers))
        subgroups = [
            str(g.get("subgroup"))
            for g in (lesson.get("unionGroups") or [])
            if g and g.get("subgroup")
        ]
        if subgroups:
            details.append(f"подгр. {', '.join(subgroups)}")
    else:
        groups = []
        for g in lesson.get("unionGroups") or []:
            if not g:
                continue
            g_name = (g.get("group") or {}).get("name")
            if g_name:
                sub = g.get("subgroup")
                groups.append(f"{g_name} (подгр. {sub})" if sub else str(g_name))
        if groups:
            details.append(html.escape(", ".join(groups)))

    sub_parts: list[str] = []
    if details:
        sub_parts.append(f"<i>{' · '.join(details)}</i>")
    if cabinet and not (
        is_async and ("асинхр" in str(cabinet).lower() or "async" in str(cabinet).lower())
    ):
        sub_parts.append(f"ауд. <b>{html.escape(str(cabinet))}</b>")
    if sub_parts:
        lines.append(" - ".join(sub_parts))

    return "\n".join(lines)


def _parse_hhmm(time_str: str) -> int | None:
    try:
        parts = time_str.strip().split(":")
        if len(parts) != 2:
            return None
        return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return None


def _plural_ru(n: int, one: str, few: str, many: str) -> str:
    if 11 <= (n % 100) <= 14:
        return many
    last = n % 10
    if last == 1:
        return one
    if 2 <= last <= 4:
        return few
    return many


def _format_duration_ru(minutes: int) -> str:
    hours, mins = divmod(minutes, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours} {_plural_ru(hours, 'час', 'часа', 'часов')}")
    if mins:
        parts.append(f"{mins} мин.")
    return " ".join(parts) if parts else "0 мин."


def _format_gap(prev_lesson: dict[str, Any], curr_lesson: dict[str, Any]) -> str | None:
    prev_end_min = _parse_hhmm(str(prev_lesson.get("endTime") or ""))
    curr_start_min = _parse_hhmm(str(curr_lesson.get("startTime") or ""))
    if prev_end_min is not None and curr_start_min is not None:
        diff = curr_start_min - prev_end_min
        if diff >= 45:
            return f"⏳ <i>Окно: {_format_duration_ru(diff)}</i>"
        return None

    try:
        prev_num = int(prev_lesson.get("lessonNumber") or 0)
        curr_num = int(curr_lesson.get("lessonNumber") or 0)
    except (TypeError, ValueError):
        return None
    if prev_num > 0 and curr_num > 0 and curr_num - prev_num > 1:
        gap_count = curr_num - prev_num - 1
        unit = _plural_ru(gap_count, "пара", "пары", "пар")
        return f"⏳ <i>Окно: {gap_count} {unit}</i>"
    return None


def _format_day_lessons(lessons: list[dict[str, Any]], category: str) -> str:
    sorted_lessons = sorted(
        lessons,
        key=lambda l: (int(l.get("lessonNumber") or 0), str(l.get("startTime") or "")),
    )
    parts: list[str] = []
    prev_lesson: dict[str, Any] | None = None
    for lesson in sorted_lessons:
        if prev_lesson is not None:
            gap = _format_gap(prev_lesson, lesson)
            if gap:
                parts.append(gap)
        parts.append(_format_lesson(lesson, category))
        prev_lesson = lesson
    return f"\n\n{_LESSON_SEPARATOR}\n\n".join(parts)


def _chunk_day_blocks(header: str, day_blocks: list[str]) -> list[str]:
    messages: list[str] = []
    current = header
    for block in day_blocks:
        if current == header:
            candidate = f"{current}\n\n{block}\n"
        else:
            candidate = f"{current}\n\n{_DAY_SEPARATOR}\n\n{block}\n"
        if len(candidate) > 3800:
            messages.append(current.strip())
            current = f"{block}\n"
        else:
            current = candidate
    if current.strip():
        messages.append(current.strip())
    return messages


def format_day_schedule(
    schedule: WeekSchedule,
    target_date: date,
    today: date | None = None,
) -> str:
    date_iso = target_date.isoformat()
    day_lessons = [l for l in schedule.lessons if l.get("date") == date_iso]

    header = (
        f"📅 <b>{_format_date_ru(date_iso, today=today)}</b>\n"
        f"{_format_role_header(schedule.category, schedule.target_name)}\n"
    )

    if not day_lessons:
        return f"{header}\n\n<i>Нет занятий</i>"

    body = _format_day_lessons(day_lessons, schedule.category)
    return f"{header}\n\n{body}"


def _week_dates(schedule: WeekSchedule, extra_dates: set[str] | None = None) -> list[str]:
    dates_set = {str(l.get("date") or "") for l in schedule.lessons if l.get("date")}
    if extra_dates:
        dates_set.update(d for d in extra_dates if d)
    if schedule.start_date:
        try:
            start_dt = datetime.strptime(schedule.start_date, "%Y-%m-%d").date()
            for offset in range(6):
                dates_set.add((start_dt + timedelta(days=offset)).isoformat())
        except ValueError:
            pass
    return sorted(dates_set)


def format_week_schedule(
    schedule: WeekSchedule,
    title_prefix: str = "📆 Расписание на неделю",
    today: date | None = None,
) -> list[str]:
    """Format weekly schedule as a table-like view, splitting into chunks if needed."""
    period = ""
    if schedule.start_date and schedule.end_date:
        try:
            s = datetime.strptime(schedule.start_date, "%Y-%m-%d").strftime("%d.%m")
            e = datetime.strptime(schedule.end_date, "%Y-%m-%d").strftime("%d.%m.%Y")
            period = f" ({s}–{e})"
        except ValueError:
            period = f" ({schedule.start_date} — {schedule.end_date})"

    header = (
        f"<b>{html.escape(title_prefix)}{period}</b>\n"
        f"{_format_role_header(schedule.category, schedule.target_name)}\n"
    )

    if not schedule.lessons:
        return [header + "\nНа этой неделе занятий нет 🎉"]

    by_date: dict[str, list[dict[str, Any]]] = {}
    for lesson in schedule.lessons:
        d = str(lesson.get("date") or "")
        by_date.setdefault(d, []).append(lesson)

    day_blocks: list[str] = []
    for d in _week_dates(schedule):
        day_header = f"📌 <b>{_format_date_ru(d, today=today)}</b>"
        if d in by_date:
            lessons_text = _format_day_lessons(by_date[d], schedule.category)
            day_blocks.append(f"{day_header}\n\n{lessons_text}")
        else:
            day_blocks.append(f"{day_header}\n\n<i>Нет занятий</i>")

    return _chunk_day_blocks(header, day_blocks)


def _lesson_signature(lesson: dict[str, Any], category: str) -> dict[str, Any]:
    if category == "groups":
        participants = sorted(
            str(t.get("fio")) for t in (lesson.get("teachers") or []) if t and t.get("fio")
        )
    else:
        participants = sorted(
            f"{(g.get('group') or {}).get('name')} ({g.get('subgroup')})"
            if g.get("subgroup")
            else str((g.get("group") or {}).get("name"))
            for g in (lesson.get("unionGroups") or [])
            if g and (g.get("group") or {}).get("name")
        )
    return {
        "subject": str((lesson.get("subject") or {}).get("name") or "Без названия"),
        "cabinet": str((lesson.get("cabinet") or {}).get("name") or ""),
        "time": f"{lesson.get('startTime', '')}–{lesson.get('endTime', '')}".strip("–"),
        "participants": ", ".join(participants),
        "replacement": str(lesson.get("replacementType") or ""),
        "is_async": _is_async_lesson(lesson),
    }


def _format_modified_slot(
    num: int,
    old_group: list[dict[str, Any]],
    new_group: list[dict[str, Any]],
    category: str,
) -> str:
    if len(old_group) == 1 and len(new_group) == 1:
        old_sig = _lesson_signature(old_group[0], category)
        new_sig = _lesson_signature(new_group[0], category)

        if old_sig["time"] != new_sig["time"]:
            old_t = html.escape(old_sig["time"] or "—")
            new_t = html.escape(new_sig["time"] or "—")
            hdr = f"{_format_lesson_number(num)} <s>{old_t}</s> → <code>{new_t}</code>"
        else:
            hdr = _lesson_header(new_group[0])

        async_badge = " <i>(асинхрон)</i>" if new_sig["is_async"] else ""
        if old_sig["subject"] != new_sig["subject"]:
            subj_line = (
                f"<s>{html.escape(old_sig['subject'])}</s> → "
                f"<b>{html.escape(new_sig['subject'])}</b>"
            )
        else:
            subj_line = f"<b>{html.escape(new_sig['subject'])}</b>"

        lines = [
            f"{hdr} 🔄",
            f"{subj_line}{async_badge}",
        ]

        sub_parts: list[str] = []
        if old_sig["participants"] != new_sig["participants"]:
            old_p = html.escape(old_sig["participants"] or "—")
            new_p = html.escape(new_sig["participants"] or "—")
            sub_parts.append(f"<s>{old_p}</s> → <i>{new_p}</i>")
        elif new_sig["participants"]:
            sub_parts.append(f"<i>{html.escape(new_sig['participants'])}</i>")

        if old_sig["cabinet"] != new_sig["cabinet"]:
            old_cab = html.escape(old_sig["cabinet"] or "—")
            new_cab = html.escape(new_sig["cabinet"] or "—")
            sub_parts.append(f"ауд. <s>{old_cab}</s> → <b>{new_cab}</b>")
        elif new_sig["cabinet"] and not (
            new_sig["is_async"]
            and ("асинхр" in new_sig["cabinet"].lower() or "async" in new_sig["cabinet"].lower())
        ):
            sub_parts.append(f"ауд. <b>{html.escape(new_sig['cabinet'])}</b>")

        if sub_parts:
            lines.append(" - ".join(sub_parts))

        return "\n".join(lines)

    old_text = "\n".join(_format_lesson(l, category) for l in old_group)
    new_text = "\n".join(_format_lesson(l, category) for l in new_group)
    return f"{_format_lesson_number(num)} 🔄\n<i>Было:</i>\n{old_text}\n<i>Стало:</i>\n{new_text}"


def format_schedule_diff(
    old_lessons: list[dict[str, Any]],
    new_schedule: WeekSchedule,
    title_prefix: str = "🔔 Расписание обновилось!",
    today: date | None = None,
) -> list[str]:
    """Format the full weekly schedule highlighting added, removed, and modified lessons."""
    period = ""
    if new_schedule.start_date and new_schedule.end_date:
        try:
            s = datetime.strptime(new_schedule.start_date, "%Y-%m-%d").strftime("%d.%m")
            e = datetime.strptime(new_schedule.end_date, "%Y-%m-%d").strftime("%d.%m.%Y")
            period = f" ({s}–{e})"
        except ValueError:
            period = f" ({new_schedule.start_date} — {new_schedule.end_date})"

    header = (
        f"<b>{html.escape(title_prefix)}{period}</b>\n"
        f"{_format_role_header(new_schedule.category, new_schedule.target_name)}\n"
    )

    old_by_date: dict[str, dict[int, list[dict[str, Any]]]] = {}
    for l in old_lessons:
        d = str(l.get("date") or "")
        num = int(l.get("lessonNumber") or 0)
        old_by_date.setdefault(d, {}).setdefault(num, []).append(l)

    new_by_date: dict[str, dict[int, list[dict[str, Any]]]] = {}
    for l in new_schedule.lessons:
        d = str(l.get("date") or "")
        num = int(l.get("lessonNumber") or 0)
        new_by_date.setdefault(d, {}).setdefault(num, []).append(l)

    all_dates = _week_dates(new_schedule, extra_dates=set(old_by_date.keys()))
    if not all_dates:
        return [header + "\nНа этой неделе занятий нет 🎉"]

    day_blocks: list[str] = []
    for d in all_dates:
        old_slots = old_by_date.get(d, {})
        new_slots = new_by_date.get(d, {})
        day_parts: list[str] = []
        prev_active_lesson: dict[str, Any] | None = None

        for num in sorted(set(old_slots.keys()) | set(new_slots.keys())):
            old_group = old_slots.get(num, [])
            new_group = new_slots.get(num, [])
            if not old_group and new_group:
                for l in sorted(new_group, key=lambda x: str(x.get("startTime") or "")):
                    if prev_active_lesson is not None:
                        gap = _format_gap(prev_active_lesson, l)
                        if gap:
                            day_parts.append(gap)
                    day_parts.append(
                        _format_lesson(
                            l, new_schedule.category, extra_badge=" 🟢"
                        )
                    )
                    prev_active_lesson = l
            elif old_group and not new_group:
                for l in old_group:
                    subj = html.escape(str((l.get("subject") or {}).get("name") or "Без названия"))
                    day_parts.append(f"{_lesson_header(l)} ❌\n<s>{subj}</s>")
            else:
                sorted_new = sorted(new_group, key=lambda x: str(x.get("startTime") or ""))
                if prev_active_lesson is not None and sorted_new:
                    gap = _format_gap(prev_active_lesson, sorted_new[0])
                    if gap:
                        day_parts.append(gap)

                old_sigs = sorted(
                    json.dumps(_lesson_signature(l, new_schedule.category), sort_keys=True)
                    for l in old_group
                )
                new_sigs = sorted(
                    json.dumps(_lesson_signature(l, new_schedule.category), sort_keys=True)
                    for l in new_group
                )
                if old_sigs != new_sigs:
                    day_parts.append(
                        _format_modified_slot(num, old_group, new_group, new_schedule.category)
                    )
                else:
                    for l in sorted_new:
                        day_parts.append(_format_lesson(l, new_schedule.category))

                if sorted_new:
                    prev_active_lesson = sorted_new[-1]

        day_header = f"📌 <b>{_format_date_ru(d, today=today)}</b>"
        if day_parts:
            day_text = f"\n\n{_LESSON_SEPARATOR}\n\n".join(day_parts)
            day_blocks.append(f"{day_header}\n\n{day_text}")
        else:
            day_blocks.append(f"{day_header}\n\n<i>Нет занятий</i>")

    if not day_blocks:
        return format_week_schedule(new_schedule, title_prefix=title_prefix, today=today)

    return _chunk_day_blocks(header, day_blocks)
