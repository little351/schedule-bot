"""Отзывы и оценки преподавателей: модерация владельцем, анонимность, база только при отправке и решении."""
import asyncio
import os
import sys
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import reviews  # noqa: E402
from database import GroupRef, init_db, set_user_group  # noqa: E402
from routes import build_router, load_teachers  # noqa: E402
from tests.test_notes import TOKEN, init_data  # noqa: E402

TEACHER = next(t for d in load_teachers() for t in d.get("teachers") or [] if t.get("id"))
OTHER = next(t for d in load_teachers() for t in d.get("teachers") or []
             if t.get("id") and t["id"] != TEACHER["id"])


OWNER = 777


class Env:
    def __init__(self, tmp_path):
        self.conn = init_db(str(tmp_path / "reviews.db"))
        self.sent = []

        async def moderate(review):
            self.sent.append(review)
        app = FastAPI()
        app.include_router(build_router(self.conn, TOKEN, moderate=moderate, owner_id=OWNER))
        self.client = TestClient(app)

    def send(self, user, teacher=TEACHER, stars=5, text="Объясняет понятно"):
        return self.client.post("/api/teachers/reviews", headers={"X-Init-Data": init_data(user)},
                                json={"teacher_id": teacher["id"], "stars": stars, "text": text})

    def view(self, user=None, teacher=TEACHER):
        headers = {"X-Init-Data": init_data(user)} if user else {}
        return self.client.get("/api/teachers/reviews", params={"id": teacher["id"]}, headers=headers).json()

    def wait_sent(self, count):
        for _ in range(100):
            if len(self.sent) >= count:
                return
            time.sleep(0.01)
        raise AssertionError(f"отправлено {len(self.sent)}, ждали {count}")

    def decide(self, review, approve):
        return reviews.moderate(self.conn, review["seq"], review["version"], approve)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(reviews, "SUBMIT_EVERY", 0)
    e = Env(tmp_path)
    yield e
    e.client.close()


def test_new_review_waits_for_owner_and_is_anonymous(env):
    set_user_group(env.conn, 1, GroupRef("49.03.04", 1, "5 группа"))
    assert env.send(1, stars=4, text="  Строго,\n\n\n\nно честно ").status_code == 200
    env.wait_sent(1)
    review = env.sent[0]
    text = reviews.owner_text(review)
    assert TEACHER["name"] in text and "★★★★☆ 4/5" in text and "id 1" in text and "5 группа" in text
    assert "Строго,\n\nно честно" in text
    # до решения владельца другие не видят ни текста, ни оценки, а автор видит «на проверке»
    assert env.view(2) == {"avg": None, "count": 0, "reviews": [], "mine": None}
    assert env.view(1)["mine"]["status"] == "pending"
    assert env.decide(review, True)[0] == "ok"
    seen = env.view(2)
    assert seen["avg"] == 4 and seen["count"] == 1
    assert seen["reviews"][0]["text"] == "Строго,\n\nно честно"
    assert "telegram_id" not in str(seen) and "first_name" not in str(seen)  # автор не уходит наружу
    assert env.client.get("/api/teachers").json()["ratings"][TEACHER["id"]] == {"avg": 4, "count": 1}


def test_rejected_review_is_never_shown(env):
    env.send(1, stars=1, text="грубость")
    env.wait_sent(1)
    assert env.decide(env.sent[0], False)[0] == "ok"
    assert env.view(2)["count"] == 0
    assert env.view(1)["mine"]["status"] == "rejected"


def test_edit_keeps_old_version_until_approved(env):
    env.send(1, stars=5, text="хорошо")
    env.wait_sent(1)
    env.decide(env.sent[0], True)
    env.send(1, stars=2, text="передумал")
    env.wait_sent(2)
    assert "(изменён)" in reviews.owner_text(env.sent[1]) and "Сейчас виден прежний" in reviews.owner_text(env.sent[1])
    assert env.view(2)["reviews"][0]["text"] == "хорошо"  # пока правка на проверке
    # старая кнопка (прежняя версия) уже ничего не решает
    assert env.decide(env.sent[0], False)[0] == "stale"
    env.decide(env.sent[1], False)
    assert env.view(2)["avg"] == 5  # отклонённая правка не трогает принятый вариант
    env.send(1, stars=3, text="ещё раз")
    env.wait_sent(3)
    env.decide(env.sent[2], True)
    assert env.view(2)["avg"] == 3 and env.view(2)["count"] == 1  # один отзыв на человека


def test_stars_only_published_at_once(env):
    # решение Артёма: оценка без текста видна сразу, владельцу не приходит
    for user, stars in [(1, 5), (2, 4), (3, 4)]:
        assert env.send(user, stars=stars, text="   ").status_code == 200
    time.sleep(0.1)
    assert env.sent == []
    seen = env.view(9)
    assert seen["count"] == 3 and seen["avg"] == 4.3
    assert [r["stars"] for r in seen["reviews"]] == [4, 4, 5] and all(r["text"] == "" for r in seen["reviews"])
    assert env.view(1)["mine"]["status"] == "approved"
    assert env.client.get("/api/teachers").json()["ratings"][TEACHER["id"]] == {"avg": 4.3, "count": 3}


def test_text_still_moderated_after_stars_only(env):
    env.send(1, stars=5, text="")
    env.send(1, stars=2, text="плохо объясняет")  # дописал текст - на проверку, пока видна прежняя оценка
    env.wait_sent(1)
    assert env.view(2)["avg"] == 5 and env.view(2)["reviews"][0]["text"] == ""
    # передумал и убрал текст: снова сразу видно, старая кнопка уже ничего не решает
    env.send(1, stars=3, text="")
    assert env.view(2)["avg"] == 3
    assert env.decide(env.sent[0], True)[0] == "stale"
    assert env.view(2)["avg"] == 3 and len(env.sent) == 1


def test_same_review_twice_sends_one_message(env):
    env.send(1)
    env.send(1)
    time.sleep(0.1)
    assert len(env.sent) == 1


def test_bad_input(env):
    assert env.send(1, stars=0).status_code == 400
    assert env.send(1, stars=6).status_code == 400
    assert env.send(1, teacher={"id": "net-takogo"}).status_code == 404
    long = env.send(1, text="я" * 2000)
    assert long.status_code == 200
    env.wait_sent(1)
    assert len(env.sent[0]["text"]) == reviews.TEXT_MAX
    # без подписи Telegram отзыв не принимается
    assert env.client.post("/api/teachers/reviews", json={"teacher_id": TEACHER["id"], "stars": 5}).status_code == 403


def test_too_often(env, monkeypatch):
    monkeypatch.setattr(reviews, "SUBMIT_EVERY", 60)
    assert env.send(1, teacher=TEACHER).status_code == 200
    r = env.send(1, teacher=OTHER)
    assert r.status_code == 400 and r.json()["detail"]["code"] == "too_often"


def test_withdraw_removes_from_average(env):
    env.send(1)
    env.wait_sent(1)
    env.decide(env.sent[0], True)
    r = env.client.post("/api/teachers/reviews/delete", headers={"X-Init-Data": init_data(1)},
                        json={"teacher_id": TEACHER["id"]})
    assert r.status_code == 200 and r.json()["mine"] is None
    assert env.view(2)["count"] == 0
    assert reviews.moderate(env.conn, env.sent[0]["seq"], env.sent[0]["version"], True)[0] == "stale"


def test_reads_from_memory_and_survives_restart(env, tmp_path, monkeypatch):
    env.send(1, stars=5, text="ok")
    env.wait_sent(1)
    env.decide(env.sent[0], True)
    calls = []
    real = reviews._query
    monkeypatch.setattr(reviews, "_query", lambda *a, **k: calls.append(a[1]) or real(*a, **k))
    for _ in range(5):
        env.view(2)
        env.client.get("/api/teachers")
    assert calls == []  # чтение не трогает базу
    env.send(2, stars=4, text="хорошо")
    env.wait_sent(2)
    assert len(calls) == 1  # отправка - один запрос
    env.decide(env.sent[1], True)
    assert len(calls) == 2  # решение - один запрос
    env.send(3, stars=3, text="")
    assert len(calls) == 3  # оценка без текста - тоже один запрос
    reviews.forget(env.conn)  # как после перезапуска: всё снова из базы
    assert env.view(2)["count"] == 3


def test_database_down(env, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("Neon спит")
    monkeypatch.setattr(reviews, "_query", broken)
    reviews.forget(env.conn)
    assert env.client.get("/api/teachers/reviews", params={"id": TEACHER["id"]}).status_code == 503
    assert env.client.get("/api/teachers").json()["ratings"] == {}  # список преподавателей работает
    assert env.send(1).status_code == 503
    assert env.sent == []


def test_failed_write_changes_nothing(env, monkeypatch):
    env.view(2)  # загружено
    monkeypatch.setattr(reviews, "_write", lambda *a: (_ for _ in ()).throw(RuntimeError("нет базы")))
    assert env.send(1).status_code == 503
    assert env.view(1)["mine"] is None and env.sent == []


def test_callback_data_fits_telegram():
    review = {"seq": 123456, "version": 999}
    data = reviews.callback_data(review, True)
    assert len(data.encode()) <= 64
    assert reviews.parse_callback(data) == ("y", 123456, 999)
    assert reviews.parse_callback(reviews.hide_callback_data(review, True)) == ("t", 123456, 999)
    assert reviews.parse_callback("rv:x:1:1") is None


def test_owner_buttons(env, monkeypatch):
    """Кнопки ✅ / ❌ в боте: решение и итог в сообщении, чужое нажатие ничего не меняет."""
    import bot
    env.send(1, stars=5, text="ок")
    env.wait_sent(1)
    review = env.sent[0]
    monkeypatch.setattr(bot, "conn", env.conn)
    monkeypatch.setattr(bot, "OWNER_ID", "777")

    class Query:
        def __init__(self, data):
            self.data, self.edited = data, None
            self.message = type("M", (), {"text": reviews.owner_text(review)})()

        async def answer(self, *a, **k):
            pass

        async def edit_message_text(self, text, **k):
            self.edited = text

    def press(user_id, data):
        q = Query(data)
        update = type("U", (), {"callback_query": q, "effective_user": type("W", (), {"id": user_id})()})()
        asyncio.run(bot.review_button(update, None))
        return q

    stranger = press(5, reviews.callback_data(review, True))
    assert stranger.edited is None and env.view(2)["count"] == 0
    q = press(777, reviews.callback_data(review, True))
    assert q.edited.endswith(bot.REVIEW_RESULTS[True]) and env.view(2)["count"] == 1
    again = press(777, reviews.callback_data(review, False))
    assert "Уже решено" in again.edited and env.view(2)["count"] == 1


def test_backup_includes_reviews(env):
    from database import BACKUP_TABLES, export_backup
    import bot
    assert "teacher_reviews" in BACKUP_TABLES and "teacher_reviews" in bot.BACKUP_TITLES
    env.send(1)
    env.wait_sent(1)
    assert len(export_backup(env.conn)["tables"]["teacher_reviews"]) == 1


def test_all_ratings_listed_text_first(env):
    # Артём: «почему не видно все отзывы» - в списке все принятые оценки, с текстом первыми
    env.send(1, stars=5, text="")
    env.send(2, stars=3, text="нормально")
    env.wait_sent(1)
    env.decide(env.sent[0], True)
    env.send(3, stars=4, text="")
    items = env.view(9)["reviews"]
    assert [(r["stars"], r["text"]) for r in items] == [(3, "нормально"), (4, ""), (5, "")]
    assert env.view(9)["count"] == len(items)


def _published(env, user=1, stars=5, text="Плохой человек, дурак"):
    before = len(env.sent)
    env.send(user, stars=stars, text=text)
    env.wait_sent(before + 1)
    review = env.sent[-1]
    env.decide(review, True)
    return review


def hide(env, user, seq, mode):
    return env.client.post("/api/teachers/reviews/hide", headers={"X-Init-Data": init_data(user)},
                           json={"seq": seq, "mode": mode})


def test_owner_hides_text_keeps_stars_and_row(env):
    """Артём: оскорбление в опубликованном отзыве можно снять (текст или целиком), из базы ничего не удаляется."""
    review = _published(env)
    env.send(2, stars=1, text="")
    assert env.view(OWNER)["owner"] is True and all("seq" in r for r in env.view(OWNER)["reviews"])
    assert "owner" not in env.view(3) and all("seq" not in r for r in env.view(3)["reviews"])
    # не владелец не может, даже зная номер
    assert hide(env, 3, review["seq"], "text").status_code == 403
    assert env.view(3)["reviews"][0]["text"]
    seen = hide(env, OWNER, review["seq"], "text").json()
    assert seen["count"] == 2 and seen["avg"] == 3 and all(not r["text"] for r in seen["reviews"])
    assert env.view(1)["mine"]["status"] == "text_removed"
    row = env.conn.execute("SELECT text, stars, status FROM teacher_reviews WHERE seq = ?", (review["seq"],)).fetchone()
    assert tuple(row) == ("Плохой человек, дурак", 5, "text_removed")  # строка и исходный текст на месте
    # повторно снимать текст нечего, а отзыв целиком можно
    assert reviews.owner_hide(env.conn, review["seq"], True)[0] == "nothing"
    seen = hide(env, OWNER, review["seq"], "all").json()
    assert seen["count"] == 1 and seen["avg"] == 1
    assert env.client.get("/api/teachers").json()["ratings"][TEACHER["id"]] == {"avg": 1, "count": 1}
    assert env.view(1)["mine"]["status"] == "removed"
    assert env.conn.execute("SELECT COUNT(*) FROM teacher_reviews").fetchone()[0] == 2
    assert hide(env, OWNER, 999, "all").status_code == 404


def test_hidden_review_survives_restart(env):
    review = _published(env)
    reviews.owner_hide(env.conn, review["seq"], False)
    reviews.forget(env.conn)
    assert env.view(2)["count"] == 0 and env.view(1)["mine"]["status"] == "removed"


def test_no_owner_id_means_no_one_can_hide(tmp_path, monkeypatch):
    monkeypatch.delenv("OWNER_ID", raising=False)
    app = FastAPI()
    app.include_router(build_router(init_db(str(tmp_path / "r.db")), TOKEN))
    with TestClient(app) as client:
        r = client.post("/api/teachers/reviews/hide", headers={"X-Init-Data": init_data(0)}, json={"seq": 1})
        assert r.status_code in (401, 403)


def test_owner_bot_command_and_buttons(env, monkeypatch):
    """/reviews pub показывает опубликованные с кнопками, /reviews text|del N снимает, чужим ничего."""
    import bot
    review = _published(env, text="Текст с оскорблением")
    monkeypatch.setattr(bot, "conn", env.conn)
    monkeypatch.setattr(bot, "OWNER_ID", str(OWNER))

    class Msg:
        def __init__(self):
            self.replies = []

        async def reply_text(self, text, reply_markup=None, **k):
            self.replies.append((text, reply_markup))

    def command(*args):
        msg = Msg()
        update = type("U", (), {"message": msg, "effective_user": type("W", (), {"id": OWNER})()})()
        asyncio.run(bot.reviews_command(update, type("C", (), {"args": list(args)})()))
        return msg.replies

    replies = command("pub", "оскорбл")
    assert "Текст с оскорблением" in replies[1][0] and f"№{review['seq']}" in replies[1][0]
    buttons = [b.callback_data for b in replies[1][1].inline_keyboard[0]]
    assert buttons == [f"rv:t:{review['seq']}:{review['version']}", f"rv:h:{review['seq']}:{review['version']}"]
    assert "не нашлось" in command("pub", "нет такого слова")[0][0]

    class Query:
        def __init__(self, data):
            self.data, self.edited = data, None
            self.message = type("M", (), {"text": "отзыв"})()

        async def answer(self, *a, **k):
            pass

        async def edit_message_text(self, text, **k):
            self.edited = text

    def press(user_id, data):
        q = Query(data)
        update = type("U", (), {"callback_query": q, "effective_user": type("W", (), {"id": user_id})()})()
        asyncio.run(bot.review_button(update, None))
        return q

    assert press(5, buttons[0]).edited is None and env.view(2)["reviews"][0]["text"]
    assert press(OWNER, buttons[0]).edited.endswith(bot.REVIEW_HIDDEN[True])
    assert env.view(2)["reviews"][0]["text"] == "" and env.view(2)["count"] == 1
    assert "не опубликовано" in press(OWNER, buttons[0]).edited
    assert "убран" in command("del", str(review["seq"]))[0][0]
    assert env.view(2)["count"] == 0
    assert "нет" in command("del", "999")[0][0]
    assert "/reviews pub" in command("text")[0][0]  # без номера - подсказка
