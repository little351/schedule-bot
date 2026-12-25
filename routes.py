"""HTTP API мини-приложения. Используется и боевым сервером (main.py), и локальным (api.py)."""
import asyncio
import json
import logging
import os
import re
import threading
import time
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel

from database import (
    DAYS_ORDER, PRACTICE_SLOT, TIME_SLOTS, WEEKDAY_MAP, GroupRef, get_catalog, get_day_lessons,
    get_groups, get_relative_week_sheet, get_user_group, get_week_schedule_grid, set_user_group,
    touch_user, NOTES_LIMIT, get_lessons_on_date, now_local, schedule_version, add_note, count_notes, delete_note, get_group_subjects, list_notes, update_note,
)
from database import db_session
from datetime import timedelta
from formatting import trim_trailing_empty
import exams
import lms_sync
import news
import reviews
import santa
from telegram_auth import MAX_AGE_SECONDS, READ_MAX_AGE_SECONDS, validate_init_data

logger = logging.getLogger(__name__)

TEACHERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "teachers.json")
CAMPUS_MAP_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "campus_map.png")
CAMPUS_MAP_PAUSE = 10  # секунд между повторными схемами одному пользователю: случайные двойные нажатия не шлют дубли


GZIP_MIN_SIZE = 1000  # меньше этого сжатие почти ничего не даёт (ответ вебхука, короткие ответы API)


def add_common_middleware(app: FastAPI):
    """Общие настройки сервера для main.py и api.py: CORS и сжатие ответов. index.html мини-аппа
    в gzip весит в 3–4 раза меньше (75 -> 20 КБ), поэтому быстрее открывается на мобильном интернете.
    Сжимается только то, что браузер просит (Accept-Encoding: gzip); картинки не сжимаются."""
    app.add_middleware(GZipMiddleware, minimum_size=GZIP_MIN_SIZE, compresslevel=6)
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])


_teachers_cache = {}  # путь -> (время изменения файла, кафедры): 111 КБ JSON не разбираются на каждое открытие


def load_teachers(path=TEACHERS_FILE):
    """Кафедры и преподаватели из data/teachers.json; нет файла или он испорчен - пустой список.
    Разобранный файл держится в памяти, пока он не поменялся на диске."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return []
    cached = _teachers_cache.get(path)
    if cached and cached[0] == mtime:
        return cached[1]
    departments = _read_teachers(path)
    _teachers_cache[path] = (mtime, departments)
    return departments


def _read_teachers(path):
    try:
        with open(path, encoding="utf-8") as f:
            departments = json.load(f).get("departments", [])
    except (OSError, ValueError, AttributeError):
        return []
    return [d for d in departments if isinstance(d, dict) and d.get("name")]


# «Иванов И.И.», «Иванов И. И.», «Гасанова-Матвеева З.А.», «Иванов И.» в тексте пары
_SHORT_NAME_RE = re.compile(r"(?<![А-Яа-яЁё])([А-ЯЁ][а-яё]+(?:-[А-ЯЁ][а-яё]+)?)\s+([А-ЯЁ])\.(?:\s?([А-ЯЁ])\.)?")
_teacher_index = {}  # id(списка кафедр) -> (кафедры, индекс): пересобирается вместе с кешем teachers.json


def _norm(word):
    return word.lower().replace("ё", "е")


def _build_teacher_index(departments):
    """(фамилия, инициалы) -> {ФИО: карточка}. Ключи и с одним инициалом, и с двумя; у двойной фамилии
    ещё и по первой части («Гасанова З.А.» в расписании -> «Гасанова-Матвеева Земфира Ариф кызы»)."""
    index = {}
    for dept in departments:
        for t in dept.get("teachers") or []:
            parts = (t.get("name") or "").split()
            if len(parts) < 2:
                continue
            card = {"id": t.get("id", ""), "name": t["name"], "position": t.get("position", ""),
                    "department": dept["name"]}
            surnames = {_norm(parts[0]), _norm(parts[0].split("-")[0])}
            initials = [_norm(parts[1][0])]
            if len(parts) > 2:
                initials.append(initials[0] + _norm(parts[2][0]))
            for surname in surnames:
                for ini in initials:
                    index.setdefault((surname, ini), {}).setdefault(t["name"], card)
    return index


def _current_teacher_index(departments=None):
    if departments is None:
        departments = load_teachers()
    cached = _teacher_index.get("current")
    if not cached or cached[0] is not departments:
        cached = (departments, _build_teacher_index(departments))
        _teacher_index["current"] = cached
    return cached[1]


def lesson_teachers(subject, departments=None):
    """Преподаватели пары по тексту из расписания: [{"short": «Баранов В.А.», "name": полное ФИО или "",
    "id", "position", "department"}]. Полное ФИО ставится, только если в data/teachers.json ровно один
    подходящий человек; иначе остаётся то, что написано в расписании. База не читается."""
    index = _current_teacher_index(departments)
    out, seen = [], set()
    for surname, first, second in _SHORT_NAME_RE.findall(subject or ""):
        short = f"{surname} {first}." + (f"{second}." if second else "")
        if short in seen:
            continue
        seen.add(short)
        found = index.get((_norm(surname), _norm(first + second))) or {}
        if len(found) == 1:
            out.append({"short": short, **next(iter(found.values()))})
        else:
            out.append({"short": short, "name": "", "id": "", "position": "", "department": ""})
    return out


def with_teachers(lessons):
    """Пары дня с полем teachers (для показа ФИО по нажатию в мини-аппе); у зачёта ищется его поле teacher."""
    departments = load_teachers()
    return [{**lesson, "teachers": lesson_teachers(
                (lesson["exam"].get("teacher") or "") if lesson.get("exam") else lesson["subject"], departments)}
            for lesson in lessons]


# --- Где сейчас пара у преподавателя («Преподаватели» в мини-аппе) ---
# Всё из разобранного расписания в локальной SQLite и зачётов в памяти: Neon не читается. Замены и переносы,
# которых нет в файлах, не учитываются.
EXAM_MINUTES = 90  # у зачёта в файле только начало: столько он считается идущим («сейчас»)
TEACHER_DAY_TTL = 300  # секунд держится в памяти разбор одного дня (пары и зачёты всех групп)
TEACHER_LOOKAHEAD_DAYS = 7  # сегодня пар больше нет - ищем ближайший день с парами на неделю вперёд
_teacher_days = {}  # (дата, версия расписания) -> (когда собрано, записи дня)
_teacher_days_lock = threading.Lock()
_PAREN_RE = re.compile(r"^\([^)]*\)\s*")
_WEEKDAY_RE = re.compile(r"^(понедельник|вторник|среда|четверг|пятница|суббота)\b\s*", re.IGNORECASE)


def _minutes(hhmm):
    try:
        h, m = (hhmm or "").replace(".", ":").split(":")[:2]
        return int(h) * 60 + int(m)
    except ValueError:
        return None


def _hhmm(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _clean_room(text):
    text = (text or "").strip(" ,;-–—")
    while _PAREN_RE.match(text) or _WEEKDAY_RE.match(text):  # «(англ) - вторник 511 гл.к.» -> «511 гл.к.»
        text = _WEEKDAY_RE.sub("", _PAREN_RE.sub("", text, count=1), count=1).strip(" ,;-–—")
    return text


def teacher_mentions(subject, index):
    """Преподаватели в тексте пары с аудиторией каждого: [(«Иванов И.И.», {ФИО: карточка}, аудитория)].
    Аудитория - текст после фамилии до следующей фамилии («Белицкая Л.А. 234мбк, Колесник О.В. 238мбк»); если там
    пусто, общая аудитория в конце («Василевич М.М., Лаптев С.О. 224СК»). Её может и не быть."""
    subject = subject or ""
    found = list(_SHORT_NAME_RE.finditer(subject))
    tail = _clean_room(subject[found[-1].end():]) if found else ""
    out = []
    for i, m in enumerate(found):
        surname, first, second = m.group(1), m.group(2), m.group(3) or ""
        short = f"{surname} {first}." + (f"{second}." if second else "")
        own = _clean_room(subject[m.end():found[i + 1].start() if i + 1 < len(found) else len(subject)])
        out.append((short, index.get((_norm(surname), _norm(first + second))) or {}, own or tail))
    return out


def _day_entries(conn, day, departments):
    """Пары и зачёты всех групп в день, с преподавателями и аудиториями. Держится в памяти TEACHER_DAY_TTL."""
    iso = day.strftime("%Y-%m-%d")
    key = (iso, schedule_version(conn), id(departments))
    now = time.monotonic()
    with _teacher_days_lock:
        cached = _teacher_days.get(key)
    if cached and now - cached[0] < TEACHER_DAY_TTL:
        return cached[1]
    index = _current_teacher_index(departments)
    entries = []
    for group, slot, subject in get_lessons_on_date(conn, day):
        if slot == PRACTICE_SLOT:
            continue
        start, end = (_minutes(x) for x in slot.split("-"))
        mentions = teacher_mentions(subject, index)
        if not mentions:
            continue
        title = subject[:_SHORT_NAME_RE.search(subject).start()].strip(" ,;-–—") or subject
        entries.append({"group": group, "start": start, "end": end, "subject": subject, "title": title,
                        "mentions": mentions, "exam": None})
    for group, e in exams.all_on_date(iso):
        start = _minutes(e.get("time"))
        mentions = teacher_mentions(e.get("teacher") or "", index)
        if start is None or not mentions:
            continue
        mentions = [(short, cards, e.get("room") or "") for short, cards, _ in mentions]
        entries.append({"group": group, "start": start, "end": start + EXAM_MINUTES, "subject": e["subject"],
                        "title": e["subject"], "mentions": mentions,
                        "exam": {"kind": e["kind"], "kind_title": e["kind_title"], "badge": e["badge"]}})
    with _teacher_days_lock:
        for k in [k for k, v in _teacher_days.items() if now - v[0] >= TEACHER_DAY_TTL]:
            del _teacher_days[k]
        _teacher_days[key] = (now, entries)
    return entries


def _group_label(group):
    return f"{group.name}, {group.course} курс"


def groups_text(groups):
    """Группы потока коротко: «1, 2, 5 группы, 2 курс; Т2-09-26, 1 курс»."""
    by_course = {}
    for g in groups:
        by_course.setdefault(g.course, []).append(g.name)
    parts = []
    for course in sorted(by_course):
        names = sorted(set(by_course[course]), key=lambda n: _group_sort_text(n))
        numbers = [re.fullmatch(r"(\d+)\s*группа", n, re.IGNORECASE) for n in names]
        if len(names) > 1 and all(numbers):
            text = ", ".join(m.group(1) for m in numbers) + " группы"
        else:
            text = ", ".join(names)
        parts.append(f"{text}, {course} курс")
    return "; ".join(parts)


def teacher_day(conn, teacher_name, day, departments, now_minutes=None):
    """Пары преподавателя в день по порядку; одна и та же пара у нескольких групп (поток) - одной записью.
    state: "now" идёт сейчас, "next" ближайшая следующая, "done" прошла, "later" позже (только при now_minutes).
    maybe: в расписании «Фамилия И.О.», а таких в data/teachers.json несколько."""
    merged = {}
    for e in _day_entries(conn, day, departments):
        for short, cards, room in e["mentions"]:
            if teacher_name not in cards:
                continue
            k = (e["start"], e["title"], room, bool(e["exam"]))
            item = merged.get(k)
            if not item:
                item = merged[k] = {
                    "time_start": _hhmm(e["start"]), "time_end": "" if e["exam"] else _hhmm(e["end"]),
                    "start": e["start"], "end": e["end"], "subject": e["title"], "room": room,
                    "groups": [], "refs": [], "maybe": len(cards) > 1, "short": short}
                if e["exam"]:
                    item["exam"] = e["exam"]
            if e["group"] not in item["refs"]:
                item["refs"].append(e["group"])
                item["groups"].append(_group_label(e["group"]))
            break
    items = sorted(merged.values(), key=lambda x: (x["start"], x["subject"]))
    if now_minutes is not None:
        next_set = False
        for item in items:
            if item["start"] <= now_minutes < item["end"]:
                item["state"] = "now"
            elif item["end"] <= now_minutes:
                item["state"] = "done"
            elif not next_set:
                item["state"], next_set = "next", True
            else:
                item["state"] = "later"
    for item in items:
        item.pop("start"), item.pop("end")
        item["groups"].sort(key=_group_sort_text)
        item["groups_text"] = groups_text(item.pop("refs"))
    return items


def _group_sort_text(label):
    m = re.match(r"\d+", label)
    return (int(m.group()) if m else 10 ** 6, label)


def find_teacher(departments, teacher_id="", name=""):
    for dept in departments:
        for t in dept.get("teachers") or []:
            if (teacher_id and t.get("id") == teacher_id) or (not teacher_id and name and t.get("name") == name):
                return t
    return None


def teachers_now(conn, departments, now=None):
    """Для списка «Преподаватели»: у кого сегодня пара сейчас или ещё будет. {id: {"state", "time", "room"}}.
    Только однозначные совпадения ФИО (однофамильцы с теми же инициалами не помечаются)."""
    now = now or now_local()
    minutes = now.hour * 60 + now.minute
    best = {}
    for e in _day_entries(conn, now, departments):
        if e["end"] <= minutes:
            continue
        state = "now" if e["start"] <= minutes else "next"
        for _short, cards, room in e["mentions"]:
            if len(cards) != 1:
                continue
            card = next(iter(cards.values()))
            if not card.get("id"):
                continue
            rank = (0 if state == "now" else 1, e["start"])
            if card["id"] not in best or rank < best[card["id"]][0]:
                best[card["id"]] = (rank, {"state": state, "time": _hhmm(e["start"]), "room": room})
    return {k: v[1] for k, v in best.items()}


class GroupBody(BaseModel):
    telegram_id: int = 0  # учитывается только без токена бота (локальный api.py)
    group: str
    program: Optional[str] = None
    course: Optional[int] = None


class SantaCreate(BaseModel):
    telegram_id: int = 0
    name: str = ""
    budget: str = ""
    exchange_date: str = ""


class SantaJoin(BaseModel):
    telegram_id: int = 0
    name: str = ""


class SantaCard(BaseModel):
    telegram_id: int = 0
    name: str = ""
    wishes: str = ""
    stoplist: str = ""


class SantaMember(BaseModel):
    telegram_id: int = 0
    member: int


class SantaSettings(BaseModel):
    telegram_id: int = 0
    budget: Optional[str] = None
    exchange_date: Optional[str] = None
    joins_open: Optional[bool] = None


class ReviewBody(BaseModel):
    telegram_id: int = 0
    teacher_id: str
    stars: int = 0
    text: str = ""


class ReviewHide(BaseModel):
    telegram_id: int = 0
    seq: int
    mode: str = "all"  # "text" - убрать только текст, остальное - отзыв целиком


class ReviewDelete(BaseModel):
    telegram_id: int = 0
    teacher_id: str


class SantaPlain(BaseModel):
    telegram_id: int = 0


class VisitBody(BaseModel):
    init_data: str  # старые копии мини-аппа шлют ещё src и platform: лишние поля просто не читаются


class NoteBody(BaseModel):
    subject: str = ""
    text: str = ""
    due_date: Optional[str] = None  # ГГГГ-ММ-ДД


class NotePatch(BaseModel):
    subject: Optional[str] = None
    text: Optional[str] = None
    due_date: Optional[str] = None  # пустая строка убирает дедлайн
    done: Optional[bool] = None


def _clean_note_fields(subject=None, text=None, due_date=None):
    """Проверка и очистка полей заметки; возвращает только переданные поля."""
    out = {}
    if subject is not None:
        out["subject"] = subject.strip()[:100]
    if text is not None:
        out["text"] = text.strip()[:500]
    if due_date is not None:
        due_date = due_date.strip()
        if due_date:
            try:
                datetime.strptime(due_date, "%Y-%m-%d")
            except ValueError:
                raise HTTPException(status_code=400, detail="bad_date")
        out["due_date"] = due_date or None
    return out


def build_day_slots(grid, day_name):
    subjects = [grid[day_name][t] for t in TIME_SLOTS]
    trimmed = trim_trailing_empty(subjects)
    practice = grid[day_name].get(PRACTICE_SLOT)
    if trimmed is None and not practice:
        return None
    slots = [{"time": t.replace(".", ":"), "subject": s} for t, s in zip(TIME_SLOTS, trimmed or [])]
    if practice:
        slots.append({"time": PRACTICE_SLOT, "subject": practice})
    return slots


def _group_json(group):
    return {"program": group.program, "course": group.course, "group": group.name} if group else None


def with_exams(lessons, day_exams):
    """Пары дня и зачёты по времени начала. У зачёта есть только начало; subject с типом впереди - для старых
    версий мини-аппа из кеша Telegram, новая рисует красную карточку по полю exam."""
    def minutes(item):
        start = item.get("time_start") or ""
        try:
            h, m = start.replace(".", ":").split(":")[:2]
            return int(h) * 60 + int(m)
        except ValueError:
            return 24 * 60  # «Практика» (на весь день) остаётся в конце
    items = [dict(lesson) for lesson in lessons]
    for e in day_exams:
        items.append({"time_start": e["time"], "time_end": "", "subject": f"{e['kind_title']}: {e['subject']}",
                      "exam": {"kind": e["kind"], "badge": e["badge"], "test": e["test"], "subject": e["subject"],
                               "room": e["room"], "teacher": e["teacher"]}})
    return sorted(items, key=minutes)


def schedule_freshness(group):
    """Когда расписание последний раз сверялось с сайтом вуза (МСК) и есть ли у группы недавние изменения.
    Берётся из памяти (lms_sync.status), база при этом не читается."""
    out = {}
    checked = lms_sync.status.get("checked_at")
    if checked:
        try:
            out["updated"] = datetime.fromisoformat(checked).astimezone(lms_sync.LOCAL_TZ).strftime("%d.%m")
        except ValueError:
            pass
    change = lms_sync.status.get("changed", {}).get(f"{group.program}|{group.course}|{group.name}")
    if change:
        out["changed"] = {"at": change.get("at"), "dates": change.get("dates", [])}
    return out


def build_router(conn, bot_token, send_campus_map=None, notify=None, bot_username=None, moderate=None,
                 owner_id=None) -> APIRouter:
    """send_campus_map(chat_id) - корутина, которая присылает схему вуза в чат с ботом (без бота - None).
    notify(chat_id, text) - корутина, сообщение от бота с кнопкой «Тайного Санты»; bot_username() - имя бота
    для ссылки-приглашения (без бота - None). moderate(review) - корутина, отзыв о преподавателе владельцу
    с кнопками ✅ / ❌ (без бота - None, отзыв ждёт в базе, владелец увидит его по /reviews).
    owner_id - telegram id владельца (по умолчанию OWNER_ID из окружения): ему мини-апп даёт снимать отзывы."""
    if owner_id is None:
        raw_owner = os.environ.get("OWNER_ID", "").strip()
        owner_id = int(raw_owner) if raw_owner.isdigit() else 0
    router = APIRouter(prefix="/api")
    campus_map_sent = {}  # telegram_id -> когда последний раз отправляли схему
    notify_tasks = set()

    def request_user(init_data, telegram_id, required=True, max_age=MAX_AGE_SECONDS):
        """Кто спрашивает: id из подписанных данных Telegram (заголовок X-Init-Data), чтобы нельзя было
        подставить чужой id. Без токена бота (локальный api.py) берётся telegram_id из запроса."""
        if not bot_token:
            return telegram_id
        user = validate_init_data(init_data or "", bot_token, max_age)
        if user:
            return user["id"]
        if required:
            raise HTTPException(status_code=403, detail="bad_init_data")
        return 0

    def require_group(telegram_id):
        group = get_user_group(conn, telegram_id)
        if not group:
            raise HTTPException(status_code=404, detail="group_not_set")
        return group

    @router.get("/day")
    def get_day(date: str, telegram_id: int = 0, x_init_data: str = Header(default="")):
        group = require_group(request_user(x_init_data, telegram_id, max_age=READ_MAX_AGE_SECONDS))
        try:
            target_date = datetime.strptime(date, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="bad_date")

        week_sheet, lessons = get_day_lessons(conn, group, target_date)
        day_exams = exams.on_date(group, target_date)
        if not week_sheet and not day_exams:
            raise HTTPException(status_code=404, detail="week_not_found")
        if day_exams:
            lessons = with_exams(lessons, day_exams)
        lessons = with_teachers(lessons)

        return {
            "group": group.name,
            "program": group.program,
            "week_sheet": week_sheet or "",
            "day_name": WEEKDAY_MAP.get(target_date.weekday(), "Воскресенье"),
            "date": date,
            "lessons": lessons,
            **schedule_freshness(group),
        }

    @router.get("/exams")
    def get_exams(telegram_id: int = 0, x_init_data: str = Header(default="")):
        """«Расписание сессии» в «Другом»: все зачёты, экзамены и консультации группы по порядку."""
        group = require_group(request_user(x_init_data, telegram_id, max_age=READ_MAX_AGE_SECONDS))
        return {"group": group.name, "program": group.program, "items": exams.for_group(group)}

    @router.get("/schedule")
    def get_schedule(telegram_id: int = 0, offset: int = 0, x_init_data: str = Header(default="")):
        group = require_group(request_user(x_init_data, telegram_id, max_age=READ_MAX_AGE_SECONDS))
        week_sheet = get_relative_week_sheet(conn, group, offset)
        if not week_sheet:
            raise HTTPException(status_code=404, detail="week_not_found")

        grid = get_week_schedule_grid(conn, group, week_sheet)
        days_out = []
        for day_name in DAYS_ORDER:
            slots = build_day_slots(grid, day_name)
            if slots:
                days_out.append({"day": day_name, "slots": slots})
        return {"group": group.name, "program": group.program, "week_sheet": week_sheet, "days": days_out}

    @router.get("/news")
    def get_news():
        """Новости владельца из бота (/news) для «Что нового»: из памяти, база не читается. Подпись не нужна,
        новости одни на всех. hidden - id новостей из кода, которые владелец убрал."""
        return {"items": news.load(conn), "hidden": news.hidden(conn)}

    @router.get("/teachers")
    def teachers():
        # ratings - средние по принятым отзывам (из памяти); база недоступна - список работает без них
        try:
            ratings = reviews.summary(conn)
        except reviews.ReviewsUnavailable:
            ratings = {}
        return {"departments": load_teachers(), "ratings": ratings}

    # --- Отзывы и оценки преподавателей (reviews.py): читаются из памяти, в базу - только отправка и решение ---
    moderate_tasks = set()

    def review_teacher(teacher_id):
        teacher = find_teacher(load_teachers(), teacher_id) if teacher_id else None
        if not teacher:
            raise HTTPException(status_code=404, detail="teacher_not_found")
        return teacher

    @router.get("/teachers/reviews")
    def teacher_reviews(id: str = "", telegram_id: int = 0, x_init_data: str = Header(default="")):
        """Средняя, принятые отзывы (без авторов) и свой отзыв со статусом. Подпись нужна только для своего."""
        review_teacher(id)
        user_id = request_user(x_init_data, telegram_id, required=False, max_age=READ_MAX_AGE_SECONDS)
        try:
            return reviews.teacher_view(conn, id, user_id, owner=bool(owner_id) and user_id == owner_id)
        except reviews.ReviewsUnavailable:
            raise HTTPException(status_code=503, detail="reviews_unavailable")

    @router.post("/teachers/reviews")
    async def send_review(body: ReviewBody, x_init_data: str = Header(default="")):
        teacher = review_teacher(body.teacher_id)
        user_id = request_user(x_init_data, body.telegram_id)
        user = (validate_init_data(x_init_data or "", bot_token) if bot_token else None) or {}
        group = get_user_group(conn, user_id)
        label = None
        if group is not None and getattr(group, "course", None):
            label = f"{group.name}, {group.course} курс, {group.program}"
        elif group is not None:
            label = group.name

        def run():
            review = reviews.submit(conn, user_id, teacher["id"], teacher["name"], body.stars, body.text,
                                    username=user.get("username"), first_name=user.get("first_name"),
                                    group_label=label)
            return review, reviews.teacher_view(conn, teacher["id"], user_id, owner=bool(owner_id) and user_id == owner_id)
        try:
            review, result = await asyncio.to_thread(run)
        except reviews.ReviewError as e:
            raise HTTPException(status_code=400, detail={"code": e.code, "text": e.text})
        except reviews.ReviewsUnavailable:
            raise HTTPException(status_code=503, detail="reviews_unavailable")
        if review and moderate:
            async def send():
                try:
                    await moderate(review)
                except Exception:
                    logger.exception("отзыв не отправлен владельцу на модерацию (увидит по /reviews)")
            task = asyncio.create_task(send())  # ответ мини-аппу не ждёт Telegram
            moderate_tasks.add(task)
            task.add_done_callback(moderate_tasks.discard)
        return result

    @router.post("/teachers/reviews/hide")
    async def hide_review(body: ReviewHide, x_init_data: str = Header(default="")):
        """Владелец снимает опубликованный отзыв целиком или только текст. Право проверяет сервер по подписи Telegram."""
        user_id = request_user(x_init_data, body.telegram_id)
        if not owner_id or user_id != owner_id:
            raise HTTPException(status_code=403, detail="owner_only")

        def run():
            result, review = reviews.owner_hide(conn, body.seq, body.mode == "text")
            if result == "missing":
                raise HTTPException(status_code=404, detail="review_not_found")
            return reviews.teacher_view(conn, review["teacher_id"], user_id, owner=True)
        try:
            return await asyncio.to_thread(run)
        except reviews.ReviewsUnavailable:
            raise HTTPException(status_code=503, detail="reviews_unavailable")

    @router.post("/teachers/reviews/delete")
    async def delete_review(body: ReviewDelete, x_init_data: str = Header(default="")):
        teacher = review_teacher(body.teacher_id)
        user_id = request_user(x_init_data, body.telegram_id)

        def run():
            reviews.withdraw(conn, user_id, teacher["id"])
            return reviews.teacher_view(conn, teacher["id"], user_id, owner=bool(owner_id) and user_id == owner_id)
        try:
            return await asyncio.to_thread(run)
        except reviews.ReviewsUnavailable:
            raise HTTPException(status_code=503, detail="reviews_unavailable")

    @router.get("/teachers/now")
    def teachers_now_view():
        """Метки в списке «Преподаватели»: у кого пара сейчас или позже сегодня. Подпись не нужна: только общее
        расписание из памяти и локальной SQLite, без данных пользователей и без Neon."""
        now = now_local()
        return {"date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M"),
                "teachers": teachers_now(conn, load_teachers(), now)}

    @router.get("/teachers/day")
    def teacher_day_view(id: str = "", name: str = ""):
        """Где у преподавателя пары сегодня (сейчас, дальше); если сегодня больше нет - ближайший день с парами."""
        departments = load_teachers()
        teacher = find_teacher(departments, id, name)
        if not teacher:
            raise HTTPException(status_code=404, detail="teacher_not_found")
        now = now_local()
        minutes = now.hour * 60 + now.minute
        today = teacher_day(conn, teacher["name"], now, departments, minutes)
        out = {"date": now.strftime("%Y-%m-%d"), "time": now.strftime("%H:%M"),
               "day_name": WEEKDAY_MAP[now.weekday()], "today": today, "next": None}
        if not any(item["state"] in ("now", "next", "later") for item in today):
            for shift in range(1, TEACHER_LOOKAHEAD_DAYS + 1):
                day = now + timedelta(days=shift)
                items = teacher_day(conn, teacher["name"], day, departments)
                if items:
                    out["next"] = {"date": day.strftime("%Y-%m-%d"), "day_name": WEEKDAY_MAP[day.weekday()],
                                   "items": items}
                    break
        return out

    @router.get("/catalog")
    def catalog(telegram_id: int = 0, x_init_data: str = Header(default="")):
        """Направления -> курсы -> группы и текущий выбор пользователя (без подписи - только список)."""
        user_id = request_user(x_init_data, telegram_id, required=False, max_age=READ_MAX_AGE_SECONDS)
        return {"programs": get_catalog(conn), "current": _group_json(get_user_group(conn, user_id) if user_id else None)}

    @router.get("/groups")
    def list_groups(telegram_id: int = 0, x_init_data: str = Header(default="")):
        # старый вариант списка (его вызывают закешированные версии мини-приложения)
        user_id = request_user(x_init_data, telegram_id, required=False, max_age=READ_MAX_AGE_SECONDS)
        current = get_user_group(conn, user_id) if user_id else None
        groups = get_groups(conn, current.program, current.course) if current else get_groups(conn)
        return {"groups": [g.name for g in groups], "current": current.name if current else None}

    @router.post("/group")
    def choose_group(body: GroupBody, x_init_data: str = Header(default="")):
        user_id = request_user(x_init_data, body.telegram_id)
        if body.program and body.course is not None:
            group = GroupRef(body.program, body.course, body.group)
            if group not in get_groups(conn):
                raise HTTPException(status_code=400, detail="unknown_group")
        else:
            # старый вариант без направления: ищем по названию, предпочитая направление пользователя
            current = get_user_group(conn, user_id)
            matches = [g for g in get_groups(conn) if g.name == body.group]
            if not matches:
                raise HTTPException(status_code=400, detail="unknown_group")
            group = next((g for g in matches if current and (g.program, g.course) == (current.program, current.course)),
                         matches[0])
        set_user_group(conn, user_id, group)
        return _group_json(group)

    @router.post("/visit")
    def visit(body: VisitBody):
        """Мини-апп сообщает о заходе: по подписанным данным Telegram запоминаем username и время.
        Большинство пользователей после выбора группы пишут боту редко и открывают только мини-апп."""
        user = validate_init_data(body.init_data, bot_token)
        if not user:
            raise HTTPException(status_code=403, detail="bad_init_data")
        touch_user(conn, user["id"], user.get("username"),  # только память, в базу - пачкой раз в час
                   " ".join(filter(None, [user.get("first_name"), user.get("last_name")])) or None)
        return {"ok": True}

    @router.post("/track")
    def track():
        """Статистика действий убрана; адрес оставлен пустым для старых версий мини-аппа из кеша Telegram."""
        return {"ok": True}

    def note_user(init_data):
        """Заметки видит и меняет только сам пользователь: личность берётся из подписанных данных Telegram."""
        user = validate_init_data(init_data or "", bot_token)
        if not user:
            raise HTTPException(status_code=403, detail="bad_init_data")
        return user["id"]

    @router.get("/notes")
    def notes(x_init_data: str = Header(default="")):
        user_id = note_user(x_init_data)
        group = get_user_group(conn, user_id)
        return {"notes": list_notes(conn, user_id), "subjects": get_group_subjects(conn, group) if group else []}

    @router.post("/notes")
    def create_note(body: NoteBody, x_init_data: str = Header(default="")):
        user_id = note_user(x_init_data)
        fields = _clean_note_fields(body.subject, body.text, body.due_date)
        fields.setdefault("due_date", None)
        if not fields["subject"] and not fields["text"]:
            raise HTTPException(status_code=400, detail="empty_note")
        with db_session():  # проверка, запись и новый список - одним соединением с базой
            if count_notes(conn, user_id) >= NOTES_LIMIT:
                raise HTTPException(status_code=400, detail="too_many_notes")
            add_note(conn, user_id, fields["subject"], fields["text"], fields["due_date"])
            return {"notes": list_notes(conn, user_id)}

    @router.patch("/notes/{note_id}")
    def change_note(note_id: int, body: NotePatch, x_init_data: str = Header(default="")):
        user_id = note_user(x_init_data)
        fields = _clean_note_fields(body.subject, body.text, body.due_date)
        if body.done is not None:
            fields["done"] = 1 if body.done else 0
        with db_session():
            if not update_note(conn, user_id, note_id, **fields):
                raise HTTPException(status_code=404, detail="note_not_found")
            return {"notes": list_notes(conn, user_id)}

    @router.delete("/notes/{note_id}")
    def remove_note(note_id: int, x_init_data: str = Header(default="")):
        user_id = note_user(x_init_data)
        with db_session():
            if not delete_note(conn, user_id, note_id):
                raise HTTPException(status_code=404, detail="note_not_found")
            return {"notes": list_notes(conn, user_id)}

    @router.post("/campus-map")
    async def campus_map(x_init_data: str = Header(default="")):
        """Кнопка «Получить схему вуза»: бот присылает картинку в чат, мини-апп после ответа закрывается."""
        user = validate_init_data(x_init_data or "", bot_token, READ_MAX_AGE_SECONDS)
        if not user:
            raise HTTPException(status_code=403, detail="bad_init_data")
        if not send_campus_map:
            raise HTTPException(status_code=503, detail="no_bot")
        now = time.monotonic()
        if now - campus_map_sent.get(user["id"], -CAMPUS_MAP_PAUSE) < CAMPUS_MAP_PAUSE:
            return {"ok": True}  # только что отправили
        campus_map_sent[user["id"]] = now
        try:
            await send_campus_map(user["id"])
        except Exception:
            campus_map_sent.pop(user["id"], None)
            raise HTTPException(status_code=502, detail="send_failed")  # например, бот заблокирован
        return {"ok": True}

    # --- «Тайный Санта» (santa.py): всё из памяти сервера, в базу - только редкие записи ---
    def santa_out(user_id):
        result = santa.view(conn, user_id, get_user_group(conn, user_id))
        try:
            username = bot_username() if bot_username else None
        except Exception:  # бот ещё не инициализирован
            username = None
        result["invite"] = f"https://t.me/{username}?start=santa" if username else None
        return result

    async def send_notices(notices):
        for chat_id, text in notices:
            try:
                await notify(chat_id, text)
            except Exception:
                logger.info("уведомление Санты не доставлено %s (бот заблокирован?)", chat_id)
            await asyncio.sleep(0.05)  # Telegram пропускает около 30 сообщений в секунду

    def santa_user(init_data, telegram_id, max_age=MAX_AGE_SECONDS):
        """(id, @username): username берётся из подписанных данных Telegram и показывается группе в игре."""
        user_id = request_user(init_data, telegram_id, max_age=max_age)
        user = validate_init_data(init_data or "", bot_token, max_age) if bot_token else None
        return user_id, (user or {}).get("username")

    async def santa_action(who, action, *args, **kwargs):
        user_id, username = who
        def run():
            notices = action(conn, user_id, get_user_group(conn, user_id), *args, **kwargs)
            if bot_token:  # без бота (api.py) username неизвестен, не затираем
                santa.remember_username(conn, user_id, username)
            return notices, santa_out(user_id)
        try:
            notices, result = await asyncio.to_thread(run)
        except santa.SantaError as e:
            raise HTTPException(status_code=400, detail={"code": e.code, "text": e.text})
        except santa.SantaUnavailable:
            raise HTTPException(status_code=503, detail="santa_unavailable")
        if notices and notify:
            task = asyncio.create_task(send_notices(notices))  # ответ мини-аппу не ждёт рассылки
            notify_tasks.add(task)
            task.add_done_callback(notify_tasks.discard)
        return result

    @router.get("/santa")
    def santa_view(telegram_id: int = 0, x_init_data: str = Header(default="")):
        user_id, username = santa_user(x_init_data, telegram_id, max_age=READ_MAX_AGE_SECONDS)
        try:
            result = santa_out(user_id)
            if bot_token:  # сменил @username - список обновится у всех (только память, в базу с пачкой)
                santa.remember_username(conn, user_id, username)
            return result
        except santa.SantaUnavailable:
            raise HTTPException(status_code=503, detail="santa_unavailable")

    @router.post("/santa/create")
    async def santa_create(body: SantaCreate, x_init_data: str = Header(default="")):
        who = santa_user(x_init_data, body.telegram_id)
        return await santa_action(who, santa.create, body.name, body.budget, body.exchange_date, username=who[1])

    @router.post("/santa/join")
    async def santa_join(body: SantaJoin, x_init_data: str = Header(default="")):
        who = santa_user(x_init_data, body.telegram_id)
        return await santa_action(who, santa.join, body.name, username=who[1])

    @router.post("/santa/leave")
    async def santa_leave(body: SantaPlain, x_init_data: str = Header(default="")):
        return await santa_action(santa_user(x_init_data, body.telegram_id), santa.leave)

    @router.post("/santa/card")
    async def santa_card(body: SantaCard, x_init_data: str = Header(default="")):
        return await santa_action(santa_user(x_init_data, body.telegram_id), santa.save_card,
                                  body.name, body.wishes, body.stoplist)

    @router.post("/santa/remove")
    async def santa_remove(body: SantaMember, x_init_data: str = Header(default="")):
        return await santa_action(santa_user(x_init_data, body.telegram_id), santa.remove, body.member)

    @router.post("/santa/organizer")
    async def santa_organizer(body: SantaMember, x_init_data: str = Header(default="")):
        return await santa_action(santa_user(x_init_data, body.telegram_id), santa.set_organizer, body.member)

    @router.post("/santa/settings")
    async def santa_settings(body: SantaSettings, x_init_data: str = Header(default="")):
        return await santa_action(santa_user(x_init_data, body.telegram_id), santa.settings,
                                  body.budget, body.exchange_date, body.joins_open)

    @router.post("/santa/draw")
    async def santa_draw(body: SantaPlain, x_init_data: str = Header(default="")):
        return await santa_action(santa_user(x_init_data, body.telegram_id), santa.draw)

    # Игра «Блоки» и её магазин убраны (декабрь 2026): адресов /api/game/* и /api/blocks/* больше нет,
    # старая копия мини-аппа получает 404, а неотправленный счёт просто остаётся у неё на телефоне.
    # Таблицы рекордов и кошельков в базе не трогаются и по-прежнему входят в резервную копию.

    return router
