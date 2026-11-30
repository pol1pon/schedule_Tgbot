import hashlib
import html
import json
import re
from dataclasses import dataclass
from datetime import date, datetime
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


def _format_date_ru(date_str: str) -> str:
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d").date()
        weekday = WEEKDAYS_RU.get(dt.weekday(), "")
        return f"{weekday}, {dt.strftime('%d.%m.%Y')}"
    except ValueError:
        return date_str


def _format_lesson(lesson: dict[str, Any], category: str) -> str:
    num_badge = _format_lesson_number(lesson.get("lessonNumber", "?"))
    start = lesson.get("startTime", "")
    end = lesson.get("endTime", "")
    time_part = f"{start}–{end}" if start and end else ""

    subject = html.escape(str((lesson.get("subject") or {}).get("name") or "Без названия"))
    cabinet = (lesson.get("cabinet") or {}).get("name")

    replacement = lesson.get("replacementType")
    repl_badge = (
        " 🔄 <i>(замена)</i>"
        if replacement and str(replacement).lower() != "none"
        else ""
    )

    lines = [f"{num_badge} <b>{subject}</b>{repl_badge}"]

    meta_parts: list[str] = []
    if time_part:
        meta_parts.append(f"🕒 <code>{time_part}</code>")
    if cabinet:
        meta_parts.append(f"🚪 ауд. <b>{html.escape(str(cabinet))}</b>")
    if meta_parts:
        lines.append(" · ".join(meta_parts))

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
        detail_icon = "👤"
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
        detail_icon = "👥"

    if details:
        lines.append(f"{detail_icon} <i>{' · '.join(details)}</i>")

    return "\n".join(lines)


def format_day_schedule(schedule: WeekSchedule, target_date: date) -> str:
    date_iso = target_date.isoformat()
    day_lessons = [l for l in schedule.lessons if l.get("date") == date_iso]
    day_lessons.sort(key=lambda l: (int(l.get("lessonNumber") or 0), str(l.get("startTime") or "")))

    header = (
        f"📅 <b>{_format_date_ru(date_iso)}</b>\n"
        f"{_format_role_header(schedule.category, schedule.target_name)}\n"
    )

    if not day_lessons:
        return header + "\nЗанятий нет 🎉"

    body = "\n\n".join(_format_lesson(l, schedule.category) for l in day_lessons)
    return f"{header}\n<blockquote>{body}</blockquote>"


def format_week_schedule(schedule: WeekSchedule, title_prefix: str = "📆 Расписание на неделю") -> list[str]:
    """Format weekly schedule, splitting into chunks if message exceeds Telegram limit."""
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
    for d in sorted(by_date.keys()):
        lessons = sorted(
            by_date[d],
            key=lambda l: (int(l.get("lessonNumber") or 0), str(l.get("startTime") or "")),
        )
        lessons_text = "\n\n".join(_format_lesson(l, schedule.category) for l in lessons)
        day_blocks.append(f"📌 <b>{_format_date_ru(d)}</b>\n<blockquote>{lessons_text}</blockquote>")

    messages: list[str] = []
    current = header
    for block in day_blocks:
        candidate = f"{current}\n{block}\n"
        if len(candidate) > 3800:
            messages.append(current.strip())
            current = f"{block}\n"
        else:
            current = candidate
    if current.strip():
        messages.append(current.strip())

    return messages
