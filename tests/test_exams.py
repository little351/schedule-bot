"""Расписание сессии (exams.py): разбор обоих видов файлов, группы, показ в мини-аппе и боте."""
import asyncio
import os
import sys
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("BOT_TOKEN", "123:abc")

import exams  # noqa: E402
from database import GroupRef, init_db, list_exam_parsed, save_schedule  # noqa: E402
from formatting import format_session_text, format_week_text  # noqa: E402

EXAMS_DIR = os.path.join(ROOT, "exam_files")
FILES = {
    "gr10": "49.03.04_1k_gr10-gr16_zach.xlsx",
    "gr7": "49.03.04+49.03.01_1k_gr7-gr9+t1-04-26_zach.xlsx",
    "afk": "49.04.02_1k_mp-17-26.xlsx",
    "ped_exam": "44.03.01_2k_sg2-1-25_exam.xls",
    "ped_zach": "44.03.01_2k_sg2-1-25_zach.xls",
    "afv": "49.03.02_1k_t2-09-26_zach.xls",
}
G10 = GroupRef("49.03.04", 1, "10 группа")
G14 = GroupRef("49.03.04", 1, "14 группа")
G9 = GroupRef("49.03.04", 1, "9 группа")
T104 = GroupRef("49.03.01", 1, "Т1-04-26")
SG = GroupRef("44.03.01", 2, "СГ2-1-25")
T209 = GroupRef("49.03.02", 1, "Т2-09-26")
OTHER = GroupRef("49.03.02", 1, "Т2-08-26")


def parse(name):
    return exams.parse_path(os.path.join(EXAMS_DIR, FILES[name]))


def lesson(group, date="2026-12-07 00:00:00", day="Понедельник", time="10.40-12.10", subject="Пр. Гимнастика"):
    return {"program": group.program, "program_name": "", "course": group.course, "group": group.name,
            "week_sheet": "07.12", "day": day, "date": date, "time": time, "subject": subject}


@pytest.fixture
def conn(tmp_path):
    conn = init_db(str(tmp_path / "s.db"))
    groups = [G10, G14, G9, T104, SG, T209, OTHER, GroupRef("49.03.04", 1, "1 группа"),
              GroupRef("49.03.02", 1, "Т2-07-26/1"), GroupRef("49.03.02", 1, "Т2-07-26/2")]
    save_schedule(conn, [lesson(g) for g in groups])
    exams.load(conn, EXAMS_DIR)
    return conn


def test_trainer_file_dates_columns_and_group_numbers():
    records = parse("gr10")
    assert len(records) == 71  # 10 предметов на 7 групп и вторая строка 14 группы
    pe = [r for r in records if r["subject"] == "Физическая культура и спорт" and r["token"] == "10"]
    assert pe == [{"programs": ["49.03.04"], "course": 1, "header_groups": pe[0]["header_groups"], "token": "10",
                   "date": "2026-12-16", "time": "14:50", "kind": "zachet", "subject": "Физическая культура и спорт",
                   "room": "516 мбк", "teacher": "Козлова В.В."}]
    assert any(r["date"] == "2027-01-11" for r in records)  # год берётся из ячейки даты, январь - следующий год


def test_two_programs_in_one_file_and_difzachet():
    records = parse("gr7")
    assert len(records) == 41
    assert {r["token"] for r in records} == {"Т1-04-26", "7", "8", "9"}
    assert sum(r["kind"] == "difzachet" for r in records) == 4  # «13.00 Д.з»


def test_text_dates_type_before_time_and_consultations():
    afv = parse("afv")
    assert len(afv) == 10 and {r["date"] for r in afv} >= {"2026-12-17", "2026-12-30"}
    culture = next(r for r in afv if r["subject"] == "Культурология")
    assert (culture["date"], culture["time"], culture["kind"]) == ("2026-12-29", "10:40", "zachet")  # «З 10.40»
    assert next(r for r in afv if r["date"] == "2026-12-17")["room"] == "428 мбк, 408 ауд.к."  # две аудитории

    exam = parse("ped_exam")
    assert [(r["date"], r["time"], r["kind"]) for r in exam if r["subject"] == "Физиология"] == [
        ("2027-01-12", "10:30", "consult"), ("2027-01-14", "13:00", "exam")]  # дата объединена над 4 колонками
    assert {r["kind"] for r in parse("ped_zach")} == {"zachet", "coursework"}  # «16.30 К/п»
    assert {r["kind"] for r in parse("afk")} == {"zachet", "coursework"}  # «14.50 К/р», курс словом «первый»
    assert parse("afk")[0]["course"] == 1


def test_parse_event_variants():
    assert exams.parse_event("10.40 З") == ("10:40", "zachet")
    assert exams.parse_event("13.00  З") == ("13:00", "zachet")
    assert exams.parse_event("Д.з. 13.00") == ("13:00", "difzachet")
    assert exams.parse_event("09.00 Э") == ("09:00", "exam")
    assert exams.parse_event("16.30 К") == ("16:30", "consult")
    assert exams.parse_event("14.50", "exam") == ("14:50", "exam")  # тип из колонки «Отчетность»
    assert exams.parse_event("Зачет") is None


def test_events_land_on_the_right_groups(conn):
    assert len(exams.for_group(G10)) == 12  # 10 зачётов, консультация и экзамен
    assert len(exams.for_group(G14)) == 13  # у 14 группы две строки одного предмета: показываются обе
    assert len(exams.for_group(G9)) == 11
    assert len(exams.for_group(T104)) == 10  # код группы в колонке, другое направление
    assert len(exams.for_group(SG)) == 10  # зачёты и экзамены из двух файлов вместе
    assert len(exams.for_group(T209)) == 16  # зачёты и экзамены из двух файлов
    assert exams.for_group(OTHER) == [] and exams.for_group(GroupRef("49.03.04", 1, "1 группа")) == []
    items = exams.for_group(SG)
    assert items == sorted(items, key=lambda e: (e["date"], e["time"], e["subject"]))
    # группа, которой нет в обычном расписании, ни на кого не ложится и видна владельцу
    assert ("49.04.02_1k_mp-17-26.xlsx", "repo", 6, 6) in exams.summary()
    # в отчёте /sync видно, как группа записана в файле, чтобы понять, почему не нашлась
    assert exams.unmatched_report(["49.04.02_1k_mp-17-26.xlsx"]) == ["  • МП-17-26 (49.04.02_1k_mp-17-26.xlsx): 6"]


def test_unmatched_label_shows_group_as_written():
    assert exams.unmatched_label({"token": "Т1-05-26", "header_groups": ["Т1-04-26"]}) == "Т1-05-26"
    assert exams.unmatched_label({"token": "1", "header_groups": ["МП-17-26"]}) == "МП-17-26"
    assert exams.unmatched_label({"token": 17.0, "programs": ["49.03.04"], "course": 1,
                                  "header_groups": ["10", "11"]}) == "49.03.04, 1 курс, 17 группа"


def test_subgroups_get_the_whole_group_schedule():
    groups = [GroupRef("49.03.02", 1, "Т2-07-26/1"), GroupRef("49.03.02", 1, "Т2-07-26/2"), T209]
    record = {"programs": ["49.03.02"], "course": 1, "header_groups": ["Т2-07-26"], "token": "1"}
    assert exams.match_groups(record, groups) == groups[:2]
    # латинская «T» в файле - та же группа
    assert exams.match_groups({**record, "header_groups": [], "token": "T2-09-26"}, groups) == [T209]


def test_session_button_lives_until_the_day_after_the_last_test(conn):
    last = max(e["date"] for e in exams.for_group(G10) if e["test"])
    assert last == "2027-01-18"
    assert exams.session_active(G10, datetime(2027, 1, 18, 20, 0))
    assert not exams.session_active(G10, datetime(2027, 1, 19, 0, 1))
    assert not exams.session_active(OTHER, datetime(2026, 12, 1))
    # консультация не держит кнопку: после экзамена 18.01 сессия у СГ2-1-25 закончена
    assert not exams.session_active(SG, datetime(2027, 1, 19))


def test_owner_upload_goes_to_database_and_survives_restart(conn, tmp_path):
    empty = tmp_path / "none"
    exams.load(conn, str(empty))
    assert exams.for_group(T209) == []
    content = open(os.path.join(EXAMS_DIR, FILES["afv"]), "rb").read()
    assert exams.add_file(conn, "АФВ 1 - зачеты.xls", content) == (10, 0)
    assert len(exams.for_group(T209)) == 10
    assert [i["key"] for i in list_exam_parsed(conn)] == ["афв 1 - зачеты.xls"]
    exams.load(conn, str(empty))  # перезапуск: из базы читается только готовый разбор
    assert len(exams.for_group(T209)) == 10
    with pytest.raises(ValueError):
        exams.add_file(conn, "x.xlsx", open(os.path.join(ROOT, "data", "1k", "49.03.04_1k_gr10-gr16.xlsx"), "rb").read())


def test_exam_files_are_not_read_as_regular_schedule():
    """Файлы сессии лежат вне data/: обычный разбор и его кеш их не видят (иначе ошибка в логе и разбор всех
    файлов заново на каждом старте)."""
    from schedule_parsers import list_schedule_files
    assert not any("exam_files" in p for p in list_schedule_files(os.path.join(ROOT, "data")))
    assert exams.looks_like_exams(os.path.join(EXAMS_DIR, FILES["ped_exam"]))
    assert not exams.looks_like_exams(os.path.join(ROOT, "data", "1k", "49.03.04_1k_gr10-gr16.xlsx"))


def test_week_text_puts_exams_between_lessons():
    grid = {day: {} for day in ("Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота")}
    from database import TIME_SLOTS, PRACTICE_SLOT
    for day in grid:
        grid[day] = {t: None for t in TIME_SLOTS + [PRACTICE_SLOT]}
    grid["Среда"]["10.40-12.10"] = "Пр. Гимнастика"
    grid["Среда"]["16.40-18.10"] = "Л. Анатомия"
    event = {"date": "2026-12-16", "time": "14:50", "kind": "zachet", "badge": "ЗАЧЁТ", "kind_title": "Зачёт", "test": True,
             "subject": "Физическая культура и спорт", "room": "516 мбк", "teacher": "Козлова В.В."}
    text = format_week_text("10 группа", "14.12", grid, [event])
    wednesday = text.split("*Среда:*")[1].strip().splitlines()
    # пустые пары (8:50, 13:00) не пишутся строкой «—», зачёт встаёт между парами по времени
    assert wednesday[0].startswith("*10:40\\-12:10* — Пр")
    assert wednesday[1].startswith("*14:50* — 🔵 *ЗАЧЁТ* Физическая культура и спорт \\(516 мбк")
    assert wednesday[2].startswith("*16:40\\-18:10* — Л")
    assert not any(line.endswith("—") for line in text.splitlines())
    # неделя без пар, только зачёты
    only = format_week_text("10 группа", None, None, [event], "Неделя с 14.12")
    assert "Неделя с 14\\.12" in only and "*Среда:*" in only
    session = format_session_text("10 группа", [event, {**event, "date": "2026-12-01"}], "2026-12-15")
    assert session.count("Зачёт") == 1 and "16\\.12 ср, 14:50" in session


def test_api_day_shows_exam_even_in_week_without_lessons(conn):
    from test_notes import TOKEN, init_data
    from routes import build_router
    from fastapi import FastAPI
    from database import set_user_group
    app = FastAPI()
    app.include_router(build_router(conn, TOKEN))
    client = TestClient(app)
    set_user_group(conn, 5, G10)
    headers = {"X-Init-Data": init_data(5)}
    r = client.get("/api/day?date=2026-12-16", headers=headers)  # пар на эту неделю в базе нет, зачёт есть
    assert r.status_code == 200
    item = r.json()["lessons"][0]
    assert item["time_start"] == "14:50" and item["exam"]["badge"] == "ЗАЧЁТ"
    assert item["subject"] == "Зачёт: Физическая культура и спорт"  # так увидят старые версии мини-аппа
    assert client.get("/api/day?date=2026-12-19", headers=headers).status_code == 404  # нет ни пар, ни зачётов
    r = client.get("/api/day?date=2026-12-07", headers=headers)  # обычный день: только пара
    assert [i["time_start"] for i in r.json()["lessons"]] == ["10:40"]
    items = client.get("/api/exams", headers=headers).json()["items"]
    assert len(items) == 12 and {"kind_title", "badge", "test"} <= set(items[0])


def test_api_day_sorts_exam_between_lessons(conn):
    from routes import with_exams
    lessons = [{"time_start": "8:50", "time_end": "10:20", "subject": "a"},
               {"time_start": "13:00", "time_end": "14:30", "subject": "b"},
               {"time_start": "Практика", "time_end": "", "subject": "c"}]
    event = {"time": "10:40", "kind": "zachet", "kind_title": "Зачёт", "badge": "ЗАЧЁТ", "test": True,
             "subject": "x", "room": "", "teacher": ""}
    assert [i["subject"] for i in with_exams(lessons, [event])] == ["a", "Зачёт: x", "b", "c"]


def make(user_id, text):
    sent = []

    async def reply_text(t, **kw):
        sent.append((t, kw.get("reply_markup")))

    message = SimpleNamespace(text=text, chat=SimpleNamespace(type="private"), reply_text=reply_text)
    update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=user_id), effective_chat=message.chat)
    return update, SimpleNamespace(args=[], user_data={}, bot_data={}), sent


def labels(markup):
    return [btn.text for row in markup.keyboard for btn in row]


def test_bot_session_button_and_week(conn, monkeypatch):
    import bot
    from database import set_user_group
    monkeypatch.setattr(bot, "conn", conn)
    monkeypatch.setattr(bot, "_keyboard_session", {})
    set_user_group(conn, 7, G10)
    set_user_group(conn, 8, OTHER)
    monkeypatch.setattr(bot, "now_local", lambda: datetime(2026, 12, 15, 9, 0))
    monkeypatch.setattr(exams, "now_local", lambda: datetime(2026, 12, 15, 9, 0))

    assert bot.KB_SESSION in labels(bot.user_keyboard(7))
    assert bot.KB_SESSION not in labels(bot.user_keyboard(8))

    # «Эта неделя» в неделю сессии: пар нет, зачёты есть; клавиатура с «Сессией» приходит вместе с ними
    bot._keyboard_session.clear()
    update, context, sent = make(7, bot.KB_WEEK)
    asyncio.run(bot.handle_message(update, context))
    text, markup = sent[-1]
    assert "Неделя с 14\\.12" in text and "🔵 *ЗАЧЁТ*" in text
    assert bot.KB_SESSION in labels(markup)
    asyncio.run(bot.handle_message(update, context))  # второй раз клавиатура уже есть: обычная кнопка приложения
    assert not hasattr(sent[-1][1], "keyboard")

    update, context, sent = make(7, bot.KB_SESSION)
    asyncio.run(bot.handle_message(update, context))
    assert "Расписание сессии" in sent[-1][0] and sent[-1][0].count("🔵") == 10

    # после последнего зачёта кнопка из старой клавиатуры отвечает и убирает себя
    monkeypatch.setattr(bot, "now_local", lambda: datetime(2027, 1, 19, 9, 0))
    monkeypatch.setattr(exams, "now_local", lambda: datetime(2027, 1, 19, 9, 0))
    update, context, sent = make(7, bot.KB_SESSION)
    asyncio.run(bot.handle_message(update, context))
    assert sent[-1][0] == "Сессия у твоей группы закончилась."
    assert bot.KB_SESSION not in labels(sent[-1][1])

    update, context, sent = make(8, "/exams")
    asyncio.run(bot.session_command(update, context))
    assert sent[-1][0].startswith("Расписания сессии для твоей группы пока нет")


def test_week_gets_app_button_even_when_keyboard_changes(conn, monkeypatch):
    """После перезапуска первый ответ меняет клавиатуру, и кнопка «Открыть в приложении» пропадала:
    теперь она дописывается правкой сообщения, а если Telegram откажет, ответ всё равно уходит."""
    import bot
    from telegram.error import BadRequest
    from database import set_user_group
    monkeypatch.setattr(bot, "conn", conn)
    monkeypatch.setattr(bot, "_keyboard_session", {})
    set_user_group(conn, 7, G10)
    monkeypatch.setattr(bot, "now_local", lambda: datetime(2026, 12, 15, 9, 0))
    monkeypatch.setattr(exams, "now_local", lambda: datetime(2026, 12, 15, 9, 0))

    for fail in (False, True):
        bot._keyboard_session.clear()
        sent, edits = [], []

        async def edit_reply_markup(reply_markup=None):
            if fail:
                raise BadRequest("message can't be edited")
            edits.append(reply_markup)

        async def reply_text(t, **kw):
            sent.append((t, kw.get("reply_markup")))
            return SimpleNamespace(edit_reply_markup=edit_reply_markup)

        message = SimpleNamespace(text=bot.KB_WEEK, chat=SimpleNamespace(type="private"), reply_text=reply_text)
        update = SimpleNamespace(message=message, effective_user=SimpleNamespace(id=7), effective_chat=message.chat)
        asyncio.run(bot.handle_message(update, SimpleNamespace(args=[], user_data={}, bot_data={})))
        assert bot.KB_SESSION in labels(sent[-1][1])  # клавиатура ушла с расписанием
        if not fail:
            assert edits[0].inline_keyboard[0][0].text == "📱 Открыть в приложении"


def test_owner_sends_exam_file_to_bot(conn, monkeypatch, tmp_path):
    """Файл «Расписание зачетов/экзаменов» от владельца идёт в сессию, а не в обычный разбор (там он был ошибкой)."""
    import shutil
    import bot
    monkeypatch.setattr(bot, "conn", conn)
    schedule_dir = tmp_path / "data"
    schedule_dir.mkdir()
    monkeypatch.setattr(bot, "SCHEDULE_DIR", str(schedule_dir))
    exams.load(conn, str(tmp_path / "none"))
    source = os.path.join(EXAMS_DIR, FILES["ped_exam"])

    class File:
        async def download_to_drive(self, path):
            shutil.copy(source, path)

    async def get_file(file_id):
        return File()

    update, _, sent = make(42, "")
    context = SimpleNamespace(bot=SimpleNamespace(get_file=get_file))
    document = SimpleNamespace(file_name="Педобразование 2 курс экзамены 2026.xls", file_id="x")
    asyncio.run(bot._save_upload(update, context, document))
    assert sent[-1][0] == "Готово, это расписание сессии: зачётов и экзаменов 4."
    assert len(exams.for_group(SG)) == 4
    assert os.listdir(schedule_dir) == []  # в папку обычного расписания не лёг, временный файл убран


def test_each_kind_has_its_own_color():
    """Зачёт, диф. зачёт, экзамен, курсовая и консультация различаются цветом и в боте, и в мини-аппе."""
    from formatting import EXAM_MARKS, exam_mark
    assert len(set(EXAM_MARKS.values())) == len(exams.KINDS) == 5
    assert exam_mark({"kind": "exam"}) == "🔴" and exam_mark({"kind": "zachet"}) == "🔵"
    page = open(os.path.join(ROOT, "webapp", "index.html"), encoding="utf-8").read()
    for kind in exams.KINDS:
        assert f".exam-badge.{kind} {{" in page


# --- подгрузка сессии с сайта ---

@pytest.fixture
def site_env(conn, tmp_path, monkeypatch):
    import json as _json
    import lms_sync
    monkeypatch.setenv("LMS_LOGIN", "student42")
    monkeypatch.setenv("LMS_PASSWORD", "S3cret-pass")
    exams_dir = tmp_path / "exam_files"
    exams_dir.mkdir()
    (exams_dir / "sources.json").write_text(_json.dumps({
        "base_url": "https://lms.test", "pages": [{"label": "АФК 1 курс", "url": "/course/view.php?id=15209"}]}),
        encoding="utf-8")
    exams.load(conn, str(exams_dir))
    writes = []
    real_save = exams.save_exam_file
    monkeypatch.setattr(exams, "save_exam_file", lambda *a: (writes.append(a[1]), real_save(*a)))
    return conn, str(exams_dir), writes, lms_sync


def sync(site_env, files, **kwargs):
    import httpx
    from test_lms_sync import FakeMoodle
    conn, exams_dir, _, lms_sync = site_env
    files = {"101": ("prikaz.pdf", b"%PDF-1.4 prikaz"), **files}  # второй файл страницы - не таблица
    site = FakeMoodle(files=files)
    factory = lambda base, login, password: lms_sync.MoodleClient(base, login, password,  # noqa: E731
                                                                  transport=httpx.MockTransport(site), pause=0)
    return asyncio.run(exams.run_sync(conn, client_factory=factory, exams_dir=exams_dir, **kwargs))


def test_sync_takes_exam_files_and_writes_only_changes(site_env):
    conn, exams_dir, writes, _ = site_env
    afv = open(os.path.join(EXAMS_DIR, FILES["afv"]), "rb").read()
    regular = open(os.path.join(ROOT, "data", "1k", "49.03.02_1k_t2-08-26.xls"), "rb").read()
    files = {"100": ("afv.xls", afv), "101": ("raspisanie.xls", regular)}
    report = sync(site_env, files)
    assert not report.problems, report.text()
    assert writes == ["lms:15209:afv.xls"]  # обычное расписание со страницы не взято
    assert len(exams.for_group(T209)) == 10
    assert "других таблиц 1" in report.text()
    # второй запуск: файл тот же, в базу ничего не пишется
    report = sync(site_env, files)
    assert writes == ["lms:15209:afv.xls"] and "без изменений 1" in report.text()
    # перезапуск сервера: из базы
    exams.load(conn, exams_dir)
    assert len(exams.for_group(T209)) == 10


def test_sync_drops_file_that_left_the_page(site_env):
    conn, exams_dir, writes, _ = site_env
    afv = open(os.path.join(EXAMS_DIR, FILES["afv"]), "rb").read()
    ped = open(os.path.join(EXAMS_DIR, FILES["ped_exam"]), "rb").read()
    sync(site_env, {"100": ("afv.xls", afv)})
    sync(site_env, {"100": ("ped.xls", ped)})  # на странице новый файл вместо старого
    assert exams.for_group(T209) == [] and len(exams.for_group(SG)) == 4
    exams.load(conn, exams_dir)  # и после перезапуска старый не возвращается, хотя в базе он лежит
    assert exams.for_group(T209) == [] and len(exams.for_group(SG)) == 4
    assert {i["key"] for i in list_exam_parsed(conn)} == {"lms:15209:afv.xls", "lms:15209:ped.xls"}


def test_sync_failure_keeps_previous_files(site_env):
    conn, exams_dir, writes, lms_sync = site_env
    afv = open(os.path.join(EXAMS_DIR, FILES["afv"]), "rb").read()
    sync(site_env, {"100": ("afv.xls", afv)})
    os.environ["LMS_PASSWORD"] = "wrong"
    report = sync(site_env, {"100": ("afv.xls", afv)})
    assert report.problems and "сессия" in report.problems[0]
    assert len(exams.for_group(T209)) == 10


def test_site_file_replaces_repository_file_for_its_groups(conn):
    """Файл с сайта новее файла репозитория: перенесённый зачёт не должен показываться дважды."""
    repo = exams.for_group(T209)
    moved = [dict(r, time="16:40") for r in exams.parse_path(os.path.join(EXAMS_DIR, FILES["afv"]))]
    with exams._store.lock:
        exams._store.files["lms:15209:afv.xls"] = {"name": "afv.xls", "records": moved, "source": "lms", "sha": "x"}
    exams.regroup(conn)
    now = exams.for_group(T209)
    assert len(repo) == 16 and len(now) == 10 and {e["time"] for e in now} == {"16:40"}
    assert len(exams.for_group(G10)) == 12  # другие группы файла репозитория на месте


def test_sources_list_has_all_session_pages():
    sources = exams.load_sources(EXAMS_DIR)
    urls = [p["url"] for p in sources["pages"]]
    assert len(urls) == len(set(urls)) == 50 and sources["base_url"] == "https://lms.sportedu.ru"


def test_link_without_file_is_not_a_problem(site_env):
    """На страницах курса бывают ссылки на ресурсы без файла: это строка в отчёте, а не неполадка
    (иначе владелец получал бы предупреждение каждый день, а подгрузка повторялась бы через 6 часов)."""
    import httpx
    from test_lms_sync import FakeMoodle
    conn, exams_dir, _, lms_sync = site_env
    afv = open(os.path.join(EXAMS_DIR, FILES["afv"]), "rb").read()
    site = FakeMoodle(files={"100": ("afv.xls", afv)})  # у ссылки 101 файла нет
    factory = lambda base, login, password: lms_sync.MoodleClient(base, login, password,  # noqa: E731
                                                                  transport=httpx.MockTransport(site), pause=0)
    report = asyncio.run(exams.run_sync(conn, client_factory=factory, exams_dir=exams_dir))
    assert not report.problems and "не скачались 1" in report.text()
    assert len(exams.for_group(T209)) == 10


def test_exam_dot_does_not_change_date_strip_height():
    """Точка зачёта в полосе дат не должна быть отдельной строкой (display: block), иначе полоса прыгает
    по высоте, когда в ней появляется или исчезает день с зачётом."""
    import re
    page = open(os.path.join(ROOT, "webapp", "index.html"), encoding="utf-8").read()
    rule = re.search(r"\.date-pill\.has-exam::after\s*\{([^}]*)\}", page).group(1)
    assert "position: absolute" in rule
    assert "display: block" not in rule
    assert re.search(r"\.date-pill\s*\{[^}]*position: relative", page)


def test_exam_files_of_three_faculties():
    """Файлы экзаменов (21.12): тип перед временем «К 9.00», группа «4» при одной группе в шапке, неполная таблица."""
    afv = exams.parse_path(os.path.join(EXAMS_DIR, "49.03.02_1k_t2-09-26_exam.xls"))
    assert [(r["date"], r["time"], r["kind"]) for r in afv if r["subject"] == "Социальная защита инвалидов"] == [
        ("2027-01-13", "09:00", "consult"), ("2027-01-15", "13:00", "exam")]
    rezh = exams.parse_path(os.path.join(EXAMS_DIR, "51.03.05_1k_sg2-4-26_exam.xls"))
    assert exams.match_groups(rezh[0], [GroupRef("51.03.05", 1, "СГ2-4-26"), GroupRef("51.03.05", 2, "СГ2-4-25")]) == [
        GroupRef("51.03.05", 1, "СГ2-4-26")]
    sport = exams.parse_path(os.path.join(EXAMS_DIR, "49.03.04_1k_gr10-gr16_exam.xlsx"))
    assert len(sport) == 14  # заполнен один предмет: консультация и экзамен у 7 групп, пустые строки пропущены
    assert exams.public(sport[0])["room"] == "513мбк"  # «К, Э - 513мбк»


def test_room_without_event_codes():
    assert exams.clean_room("К, Э - 513мбк") == "513мбк"
    assert exams.clean_room("К/р - 57 мбк") == "57 мбк"
    assert exams.clean_room("ауд.1, 11УСЗК") == "ауд.1, 11УСЗК"
    assert exams.clean_room("Корпус 2 - 15") == "Корпус 2 - 15"


def test_group_number_matches_code_of_program():
    """Отчёт /sync 23.12: «38.03.02, 1 курс, 5 группа» не находилась, а в расписании она «СГ1-5-26»."""
    groups = [GroupRef("38.03.02", 1, "СГ1-5-26"), GroupRef("38.03.02", 1, "СГ1-6-26"),
              GroupRef("38.03.02", 2, "СГ1-5-25"), GroupRef("51.03.05", 2, "СГ2-4-25"), GroupRef("51.03.05", 2, "СГ2-5-25"),
              GroupRef("49.04.01", 2, "МП-01-25"), GroupRef("49.04.01", 2, "МП-09-25"),
              GroupRef("49.03.02", 1, "Т2-07-26/1"), GroupRef("49.03.02", 1, "Т2-07-26/2"),
              GroupRef("49.03.04", 1, "5 группа")]

    def rec(programs, course, token, header=()):
        return {"programs": programs, "course": course, "token": token, "header_groups": list(header)}

    assert exams.match_groups(rec(["38.03.02"], 1, "5"), groups) == [GroupRef("38.03.02", 1, "СГ1-5-26")]
    assert exams.match_groups(rec(["38.03.02"], 1, "6.0"), groups) == [GroupRef("38.03.02", 1, "СГ1-6-26")]
    assert exams.match_groups(rec(["51.03.05"], 2, "5"), groups) == [GroupRef("51.03.05", 2, "СГ2-5-25")]
    # «N группа» тренерского факультета по-прежнему первой
    assert exams.match_groups(rec(["49.03.04"], 1, "5"), groups) == [GroupRef("49.03.04", 1, "5 группа")]
    # подгруппа из шапки
    assert exams.match_groups(rec(["49.03.02"], 1, "2", ["Т2-07-26/1", "Т2-07-26/2"]), groups) == [
        GroupRef("49.03.02", 1, "Т2-07-26/2")]
    # магистратура: «1» не номер из кода, гадать нельзя
    assert exams.match_groups(rec(["49.04.01"], 2, "1"), groups) == []
    # без направления номер не сопоставляется с кодами
    assert exams.match_groups(rec([], 1, "5"), groups) == [GroupRef("49.03.04", 1, "5 группа")]
