import re
from datetime import date
from database import DAYS_ORDER, PRACTICE_SLOT, TIME_SLOTS

# подпись под расписанием (то же в webapp/index.html); номер моноширинным: в Telegram он копируется нажатием
DONATION_NOTE = "Угости создателя чем-нибудь вкусным →"
DONATION_PHONE = "+79995567597"
DONATION_HINT = "(перевод по СБП)"

MDV2_SPECIAL = r'_*[]()~`>#+-=|{}.!'


def escape_md(text):
    return re.sub(f"([{re.escape(MDV2_SPECIAL)}])", r"\\\1", str(text))


def trim_trailing_empty(slots):
    last_idx = -1
    for i, subj in enumerate(slots):
        if subj:
            last_idx = i
    if last_idx == -1:
        return None
    return slots[:last_idx + 1]


WEEKDAYS_SHORT = ["пн", "вт", "ср", "чт", "пт", "сб", "вс"]


# значки тех же цветов, что плашки в мини-аппе
EXAM_MARKS = {"zachet": "🔵", "difzachet": "🟣", "exam": "🔴", "coursework": "🟠", "consult": "⚪️"}


def exam_mark(event):
    return EXAM_MARKS.get(event.get("kind"), "🔵")


def exam_line(event):
    """Зачёт строкой расписания недели (MarkdownV2): красить текст Telegram не умеет, поэтому значок."""
    details = " · ".join(x for x in (event.get("room"), event.get("teacher")) if x)
    tail = f" \\({escape_md(details)}\\)" if details else ""
    return f"*{escape_md(event['time'])}* — {exam_mark(event)} *{escape_md(event['badge'])}* {escape_md(event['subject'])}{tail}"


def format_week_text(group_name, week_sheet, grid, exams=None, week_title=None):
    """Неделя пар; exams - зачёты и экзамены этой недели (exams.in_week), встают в свои дни."""
    title = week_title or f"Неделя {week_sheet}"
    lines = [f"*{escape_md(title)}*", f"*Расписание {escape_md(group_name)}*", ""]
    by_day = {}
    for event in exams or []:
        day_index = date.fromisoformat(event["date"]).weekday()
        if day_index < len(DAYS_ORDER):
            by_day.setdefault(DAYS_ORDER[day_index], []).append(event)
    for day in DAYS_ORDER:
        subjects = [grid[day][t] for t in TIME_SLOTS] if grid else []
        trimmed = trim_trailing_empty(subjects) if subjects else None
        practice = grid[day].get(PRACTICE_SLOT) if grid else None
        day_exams = by_day.get(day, [])
        if trimmed is None and not practice and not day_exams:
            continue
        lines.append(f"*{day}:*")
        entries = []  # (минуты начала, порядок, строка): зачёт встаёт между парами по времени
        exam_starts = [_minutes(e["time"]) for e in day_exams]
        for t, subj in zip(TIME_SLOTS, trimmed or []):
            display_time = escape_md(t.replace(".", ":"))
            start, end = _minutes(t), _minutes(t.split("-")[-1])
            if not subj and any(start <= m < end for m in exam_starts):
                continue  # пустая пара, на месте которой зачёт: строка «14:50-16:20 —» только мешала бы
            entries.append((start, 0, f"*{display_time}* — {escape_md(subj)}" if subj else f"*{display_time}* —"))
        for event in day_exams:
            entries.append((_minutes(event["time"]), 1, exam_line(event)))
        lines.extend(line for _, _, line in sorted(entries, key=lambda e: (e[0], e[1])))
        if practice:
            lines.append(f"*{PRACTICE_SLOT}* — {escape_md(practice)}")
        lines.append("")
    return "\n".join(lines).strip()


def _minutes(text):
    m = re.match(r"(\d{1,2})[.:](\d{2})", text)
    return int(m.group(1)) * 60 + int(m.group(2)) if m else 0


def format_session_text(group_title, events, today):
    """Список зачётов и экзаменов группы для кнопки «Сессия» (/exams): с сегодняшнего дня."""
    upcoming = [e for e in events if e["date"] >= today]
    lines = ["*🎓 Расписание сессии*", f"*{escape_md(group_title)}*", ""]
    for event in upcoming:
        d = date.fromisoformat(event["date"])
        when = f"{d:%d.%m} {WEEKDAYS_SHORT[d.weekday()]}, {event['time']}"
        lines.append(f"{exam_mark(event)} *{escape_md(when)}* — *{escape_md(event['kind_title'])}*")
        lines.append(escape_md(event["subject"]))
        details = " · ".join(x for x in (event.get("room"), event.get("teacher")) if x)
        if details:
            lines.append(f"_{escape_md(details)}_")
        lines.append("")
    return "\n".join(lines).strip()


def with_donation_note(text):
    """Текст расписания (MarkdownV2) с подписью через пустую строку."""
    return f"{text}\n\n{escape_md(DONATION_NOTE)} `{DONATION_PHONE}` {escape_md(DONATION_HINT)}"
