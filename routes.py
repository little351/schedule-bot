"""HTTP API мини-приложения. Используется и боевым сервером (main.py), и локальным (api.py)."""
import asyncio
import json
import logging
import os
import re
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
    touch_user, NOTES_LIMIT, add_note, count_notes, delete_note, get_group_subjects, list_notes, update_note,
)
from database import db_session
from formatting import trim_trailing_empty
import exams
import lms_sync
import news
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


def lesson_teachers(subject, departments=None):
    """Преподаватели пары по тексту из расписания: [{"short": «Баранов В.А.», "name": полное ФИО или "",
    "id", "position", "department"}]. Полное ФИО ставится, только если в data/teachers.json ровно один
    подходящий человек; иначе остаётся то, что написано в расписании. База не читается."""
    if departments is None:
        departments = load_teachers()
    cached = _teacher_index.get("current")
    if not cached or cached[0] is not departments:
        cached = (departments, _build_teacher_index(departments))
        _teacher_index["current"] = cached
    index = cached[1]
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


def build_router(conn, bot_token, send_campus_map=None, notify=None, bot_username=None) -> APIRouter:
    """send_campus_map(chat_id) - корутина, которая присылает схему вуза в чат с ботом (без бота - None).
    notify(chat_id, text) - корутина, сообщение от бота с кнопкой «Тайного Санты»; bot_username() - имя бота
    для ссылки-приглашения (без бота - None)."""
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
        новости одни на всех."""
        return {"items": news.load(conn)}

    @router.get("/teachers")
    def teachers():
        return {"departments": load_teachers()}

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
