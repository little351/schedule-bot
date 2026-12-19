"""Преподаватель по нажатию на пару: полное ФИО из data/teachers.json по «Фамилия И.О.» в тексте пары."""
import os
import sys
from datetime import datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database import GroupRef, init_db, save_schedule, set_user_group  # noqa: E402
from routes import build_router, lesson_teachers, load_teachers  # noqa: E402

DEPTS = [
    {"name": "Кафедра философии", "teachers": [
        {"id": "moskvina-nina-viktorovna", "name": "Москвина Нина Викторовна", "position": "доцент"},
        {"id": "ivanov-ivan-petrovich", "name": "Иванов Иван Петрович", "position": "профессор"},
        {"id": "ivanov-igor-sergeevich", "name": "Иванов Игорь Сергеевич"},
        {"id": "gasanova", "name": "Гасанова-Матвеева Земфира Ариф кызы", "position": "доцент"},
        {"id": "seleznyov", "name": "Селезнёв Олег Ильич"},
    ]},
]


def short_and_full(subject):
    return [(t["short"], t["name"]) for t in lesson_teachers(subject, DEPTS)]


def test_full_name_by_surname_and_initials():
    got = lesson_teachers("Пр. Философия Москвина Н.В. 437 мбк", DEPTS)
    assert got == [{"short": "Москвина Н.В.", "id": "moskvina-nina-viktorovna", "name": "Москвина Нина Викторовна",
                    "position": "доцент", "department": "Кафедра философии"}]
    # пробел между инициалами, двойная фамилия по первой части, ё/е
    assert short_and_full("Л. Психология Москвина Н. В.") == [("Москвина Н.В.", "Москвина Нина Викторовна")]
    assert short_and_full("Пр. Методика Гасанова З.А. 309 гл.к.") == [
        ("Гасанова З.А.", "Гасанова-Матвеева Земфира Ариф кызы")]
    assert short_and_full("Л. Право Селезнев О.И.") == [("Селезнев О.И.", "Селезнёв Олег Ильич")]


def test_several_teachers_in_one_lesson():
    assert short_and_full("Пр. Плавание Москвина Н.В. , Иванов И.П. бассейн / Л. Право Москвина Н.В.") == [
        ("Москвина Н.В.", "Москвина Нина Викторовна"), ("Иванов И.П.", "Иванов Иван Петрович")]


def test_unknown_or_ambiguous_teacher_keeps_short_name():
    # двое Ивановых на «И.»: угадывать нельзя, показывается то, что в расписании
    assert short_and_full("Пр. Право Иванов И.") == [("Иванов И.", "")]
    assert short_and_full("Пр. Право Петров П.П.") == [("Петров П.П.", "")]


def test_no_teacher_and_no_false_names():
    assert lesson_teachers("Л. Теория и методика футбола Прил.1", DEPTS) == []
    assert lesson_teachers("Производственная практика: НИР (26.11–14.12)", DEPTS) == []
    assert lesson_teachers("Л. Философия и социальные науки 437 мбк", DEPTS) == []
    assert lesson_teachers("", DEPTS) == []


def test_real_teachers_file_is_read():
    assert load_teachers(), "data/teachers.json пустой или не читается"
    assert lesson_teachers("Пр. Философия Москвина Н.В.")[0]["name"] == "Москвина Нина Викторовна"


def test_day_api_returns_teachers(tmp_path):
    conn = init_db(str(tmp_path / "s.db"))
    rec = {"program": "49.03.04", "program_name": "Спорт", "course": 1, "week_sheet": "05.10", "group": "1 группа",
           "day": "Понедельник", "date": datetime(2026, 10, 5)}
    save_schedule(conn, [{**rec, "time": "8.50-10.20", "subject": "Пр. Философия Москвина Н.В. 437 мбк"},
                         {**rec, "time": "10.40-12.10", "subject": "Л. Теория и методика футбола Прил.1"}])
    set_user_group(conn, 7, GroupRef("49.03.04", 1, "1 группа"))
    app = FastAPI()
    app.include_router(build_router(conn, None))  # без токена, как локальный api.py
    lessons = TestClient(app).get("/api/day?telegram_id=7&date=2026-10-05").json()["lessons"]
    assert lessons[0]["subject"] == "Пр. Философия Москвина Н.В. 437 мбк"  # текст пары не меняется
    assert lessons[0]["teachers"][0]["name"] == "Москвина Нина Викторовна"
    assert lessons[1]["teachers"] == []


def test_exam_gets_teacher_too():
    """Зачёт в дне не раскрывался с преподавателем: теперь teachers ищутся по его полю teacher."""
    from routes import with_teachers
    exam = {"time_start": "9:00", "time_end": "", "subject": "Зачёт: Философия",
            "exam": {"kind": "z", "badge": "Зачёт", "test": True, "subject": "Философия", "room": "437",
                     "teacher": "Москвина Н.В."}}
    lesson = {"time_start": "8.50", "time_end": "10.20", "subject": "Л. Право Москвина Н.В."}
    got = with_teachers([exam, lesson])
    assert got[0]["teachers"][0]["name"] == "Москвина Нина Викторовна"
    assert got[0]["exam"] == exam["exam"] and got[0]["subject"] == exam["subject"]
    assert got[1]["teachers"][0]["name"] == "Москвина Нина Викторовна"
    no_teacher = {**exam, "exam": {**exam["exam"], "teacher": ""}}
    assert with_teachers([no_teacher])[0]["teachers"] == []
