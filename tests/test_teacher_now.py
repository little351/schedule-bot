"""«Где сейчас пара у преподавателя»: по разобранному расписанию в памяти и локальной SQLite, без Neon."""
import os
import sys
from datetime import datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database  # noqa: E402
import exams  # noqa: E402
import routes  # noqa: E402
from database import GroupRef, get_lessons_on_date, init_db, save_schedule  # noqa: E402
from routes import _current_teacher_index, build_router, teacher_day, teacher_mentions  # noqa: E402

DEPTS = [
    {"name": "Кафедра философии", "teachers": [
        {"id": "moskvina", "name": "Москвина Нина Викторовна", "position": "доцент"},
        {"id": "ivanov-ip", "name": "Иванов Иван Петрович"},
        {"id": "ivanov-is", "name": "Иванов Игорь Сергеевич"},
        {"id": "belitskaya", "name": "Белицкая Лариса Андреевна"},
        {"id": "kolesnik", "name": "Колесник Ольга Викторовна"},
    ]},
]
MONDAY = datetime(2026, 10, 5)


def rec(group, time, subject, day="Понедельник", date=MONDAY, sheet="05.10", course=1):
    return {"program": "49.03.04", "program_name": "Спорт", "course": course, "week_sheet": sheet, "group": group,
            "day": day, "date": date, "time": time, "subject": subject}


@pytest.fixture
def conn(tmp_path, monkeypatch):
    c = init_db(str(tmp_path / "s.db"))
    save_schedule(c, [
        rec("1 группа", "8.50-10.20", "Пр. Философия Москвина Н.В. 437 мбк"),
        rec("2 группа", "10.40-12.10", "Л. Психология Москвина Н.В. 216 ауд.к."),  # поток: одна лекция у двух групп
        rec("3 группа", "10.40-12.10", "Л. Психология Москвина Н.В. 216 ауд.к."),
        rec("1 группа", "13.00-14.30", "Пр. Физиология Белицкая Л.А. 234мбк, Колесник О.В. 238мбк"),
        rec("2 группа", "14.50-16.20", "Пр. Право Иванов И. 512 мбк"),  # два Ивановых на «И.»
        rec("3 группа", "16.40-18.10", "Пр. Философия Москвина Н.В."),  # аудитории нет
        rec("1 группа", "8.50-10.20", "Пр. Философия Москвина Н.В. 101", day="Вторник", date=datetime(2026, 10, 6)),
        # другая неделя: в понедельник 05.10 не показывается
        rec("1 группа", "8.50-10.20", "Пр. Логика Москвина Н.В. 999", date=datetime(2026, 10, 12), sheet="12.10"),
    ])
    monkeypatch.setattr(routes, "load_teachers", lambda *a, **k: DEPTS)
    monkeypatch.setattr(exams, "all_on_date", lambda day: [])
    routes._teacher_days.clear()

    def no_neon(*a, **k):
        raise AssertionError("Neon не должен читаться")
    monkeypatch.setattr(database, "pg_cursor", no_neon)
    monkeypatch.setattr(database, "pg_session", no_neon)
    return c


def client(conn, monkeypatch, now):
    monkeypatch.setattr(routes, "now_local", lambda: now)
    app = FastAPI()
    app.include_router(build_router(conn, "token"))  # подпись Telegram не нужна: данных пользователя нет
    return TestClient(app)


def rooms(subject):
    return [(short, room) for short, _, room in teacher_mentions(subject, {})]


def test_room_after_each_teacher_or_shared():
    assert rooms("Л. Гимнастика Парахин В.А. 162мбк") == [("Парахин В.А.", "162мбк")]
    assert rooms("Пр. Физиология Белицкая Л.А. 234мбк, Колесник О.В. 238мбк") == [
        ("Белицкая Л.А.", "234мбк"), ("Колесник О.В.", "238мбк")]
    assert rooms("Пр. Баскетбол Василевич М.М., Лаптев С.О. 224СК") == [
        ("Василевич М.М.", "224СК"), ("Лаптев С.О.", "224СК")]
    assert rooms("Пр. Иностранный язык Ходырева И.Н.(англ), Переверзева Н.А. (русск)-вторник 511,506 гл.к.") == [
        ("Ходырева И.Н.", "511,506 гл.к."), ("Переверзева Н.А.", "511,506 гл.к.")]
    assert rooms("Пр. Иностранный язык Ходырева И.Н.(англ), Переверзева Н.А. (русск)-вторник") == [
        ("Ходырева И.Н.", ""), ("Переверзева Н.А.", "")]
    assert rooms("Пр. Философия Москвина Н.В.") == [("Москвина Н.В.", "")]


def test_lessons_on_date_match_group_week(conn):
    got = get_lessons_on_date(conn, MONDAY)
    assert ("Пр. Логика Москвина Н.В. 999" not in [s for _, _, s in got])
    assert len(got) == 6
    assert get_lessons_on_date(conn, datetime(2026, 10, 11)) == []  # воскресенье


def test_teacher_day_states_stream_and_missing_room(conn):
    items = teacher_day(conn, "Москвина Нина Викторовна", MONDAY, DEPTS, now_minutes=11 * 60)
    assert [(i["time_start"], i["room"], i["state"]) for i in items] == [
        ("08:50", "437 мбк", "done"), ("10:40", "216 ауд.к.", "now"), ("16:40", "", "next")]
    assert items[1]["groups"] == ["2 группа, 1 курс", "3 группа, 1 курс"]  # поток - одной записью
    assert items[1]["groups_text"] == "2, 3 группы, 1 курс"
    assert items[1]["subject"] == "Л. Психология" and items[1]["time_end"] == "12:10"
    assert not items[1]["maybe"]


def test_groups_text_short():
    from routes import groups_text
    g = lambda name, course: GroupRef("49.03.04", course, name)  # noqa: E731
    assert groups_text([g("10 группа", 2), g("2 группа", 2), g("Т2-09-26", 1)]) == "Т2-09-26, 1 курс; 2, 10 группы, 2 курс"
    assert groups_text([g("13 группа", 1)]) == "13 группа, 1 курс"


def test_each_teacher_gets_own_room(conn):
    assert teacher_day(conn, "Колесник Ольга Викторовна", MONDAY, DEPTS)[0]["room"] == "238мбк"
    assert teacher_day(conn, "Белицкая Лариса Андреевна", MONDAY, DEPTS)[0]["room"] == "234мбк"


def test_namesakes_marked_maybe(conn):
    for name in ("Иванов Иван Петрович", "Иванов Игорь Сергеевич"):
        items = teacher_day(conn, name, MONDAY, DEPTS)
        assert len(items) == 1 and items[0]["maybe"] and items[0]["short"] == "Иванов И."


def test_api_day_now_and_next_day(conn, monkeypatch):
    c = client(conn, monkeypatch, datetime(2026, 10, 5, 11, 0))
    data = c.get("/api/teachers/day?id=moskvina").json()
    assert data["day_name"] == "Понедельник" and data["next"] is None
    assert [i["state"] for i in data["today"]] == ["done", "now", "next"]

    # после последней пары - ближайший день с парами (вторник)
    c = client(conn, monkeypatch, datetime(2026, 10, 5, 19, 0))
    data = c.get("/api/teachers/day?name=Москвина Нина Викторовна").json()
    assert all(i["state"] == "done" for i in data["today"])
    assert data["next"]["date"] == "2026-10-06" and data["next"]["items"][0]["room"] == "101"

    assert c.get("/api/teachers/day?id=nobody").status_code == 404


def test_api_now_marks_only_unambiguous(conn, monkeypatch):
    c = client(conn, monkeypatch, datetime(2026, 10, 5, 14, 0))
    busy = c.get("/api/teachers/now").json()["teachers"]
    assert busy["belitskaya"] == {"state": "now", "time": "13:00", "room": "234мбк"}
    assert busy["moskvina"] == {"state": "next", "time": "16:40", "room": ""}
    assert "ivanov-ip" not in busy and "ivanov-is" not in busy  # однофамильцы с теми же инициалами


def test_exam_counts_with_its_room(conn, monkeypatch):
    exam = {"date": "2026-10-05", "time": "12:30", "kind": "zachet", "kind_title": "Зачёт", "badge": "ЗАЧЁТ",
            "subject": "Анатомия", "room": "151 мбк", "teacher": "Колесник О.В.", "test": True}
    monkeypatch.setattr(exams, "all_on_date", lambda day: [(GroupRef("49.03.04", 1, "1 группа"), exam)])
    items = teacher_day(conn, "Колесник Ольга Викторовна", MONDAY, DEPTS, now_minutes=12 * 60 + 40)
    assert items[0]["exam"]["kind_title"] == "Зачёт" and items[0]["room"] == "151 мбк"
    assert items[0]["state"] == "now" and items[0]["time_end"] == ""


def test_cache_resets_when_schedule_reloaded(conn):
    assert teacher_day(conn, "Москвина Нина Викторовна", MONDAY, DEPTS)
    save_schedule(conn, [rec("1 группа", "8.50-10.20", "Пр. Право Белицкая Л.А. 1")])
    assert teacher_day(conn, "Москвина Нина Викторовна", MONDAY, DEPTS) == []


def test_all_on_date_from_exam_store():
    g = GroupRef("49.03.04", 1, "1 группа")
    saved = exams._store.by_group
    try:
        exams._store.by_group = {g: [{"date": "2026-12-22", "time": "10:00"}, {"date": "2026-12-23", "time": "9:00"}]}
        assert exams.all_on_date("2026-12-22") == [(g, {"date": "2026-12-22", "time": "10:00"})]
    finally:
        exams._store.by_group = saved


def test_index_shared_with_lesson_teachers():
    index = _current_teacher_index(DEPTS)
    assert set(index[("москвина", "нв")]) == {"Москвина Нина Викторовна"}


def test_webapp_wired():
    page = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "webapp", "index.html"),
                encoding="utf-8").read()
    assert "/api/teachers/now" in page and "/api/teachers/day?" in page
    assert 'id: "teacher-now-2026-12"' in page  # новость в «Что нового»
    assert "teacherNowBlock(t)" in page
